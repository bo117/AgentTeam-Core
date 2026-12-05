#!/usr/bin/env python
"""代码引擎自测 —— 不需要 API Key，也不需要你动手。

为什么要有这份
-------------
用户明确要求过：「你要自己有自测的能力，而不是需要我去测试」。

代码引擎的失败模式很隐蔽：它可能「说改完了其实没改」、
「验证失败了但咽下去」、「改错文件」。这些用眼睛看日志看不出来，
必须用**断言**卡住。

做法：写一个**按剧本回话的假模型**。真模型又贵又不确定，
而这里要验的是**引擎的控制流**（工具派发、编辑、验证兜底、评审拦截），
不是模型聪不聪明。假模型让每一次运行都完全可复现。

用法：
    .venv\\Scripts\\python 脚本\\代码自测.py
    .venv\\Scripts\\python 脚本\\代码自测.py -v     看每一步的工具往返
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# 自测跑的是假模型。真去拉 MCP server 子进程会挂住整个套件，
# 还会留下没人回收的子进程 —— 引擎里靠这个标记跳过。
os.environ.setdefault("WDA_SELFTEST", "1")
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.coding import CodingEngine as ProductionCodingEngine, Workspace  # noqa: E402
from wda.coding.tools import parse_tool_call  # noqa: E402

VERBOSE = "-v" in sys.argv or "--verbose" in sys.argv

PASS = 0
FAIL = 0
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
    else:
        FAIL += 1
    RESULTS.append((name, ok, detail))
    # >> 说明只在失败时显示<<
    # 无条件拼上去的话，200 条 PASS 每条后面都挂一句说明，
    # 读的人会以为哪里不对，而真出问题那次被噪音淹没。
    # 同一个毛病在渲染测试里也修过一次。
    tail = f"   {detail}" if (detail and not ok) else ""
    print(f"  {'PASS' if ok else 'FAIL':<5} {name}{tail}")


def section(t: str) -> None:
    print(f"\n{t}")


class CodingEngine(ProductionCodingEngine):
    """只对本脚本创建的临时夹具授权；生产默认安全策略不变。"""
    def __init__(self, root, **kwargs):
        root = Path(root).resolve()
        if root.parent != Path(tempfile.gettempdir()).resolve() or not root.name.startswith("wda-code-"):
            raise ValueError("离线测试只允许临时夹具")
        kwargs.setdefault("authorize", lambda action, params: None)
        super().__init__(root, **kwargs)


# ================================================================== 假模型


class FakeAI:
    """按**角色**回话的假模型。

    >> 这里踩过一个坑，值得记下来 <<
    第一版是按调用序号取剧本的。但引擎在 max 档会先问 3 次规划 + 1 次选优
    = **4 次调用**，剧本的前 4 项全被规划吃掉 —— 测试看到的现象是
    「模型一上来就说完成了」，于是「评审没被调用」「edit 失败没反馈」
    这些断言全红，而真正的代码其实是对的。

    所以改成**按 System Prompt 里的角色标记分发**：
    规划请求返回固定方案（不消耗剧本），实现轮才从剧本里取。
    这样测试才测的是引擎，不是猜测调用次数。
    """

    #: 各角色的识别标记。取自 wda/coding/prompts.py，改了那边要同步。
    _MARK_PLAN = "想清楚怎么做"
    _MARK_PICK = "下面是同一任务的三份方案"
    _MARK_REVIEW = "刻薄的代码评审"
    _MARK_CODER = "动手改代码的工程师"

    def __init__(self, script: list[str], *, review: dict | None = None,
                 plan: str = "先读 util.py 看清楚，改掉那一行，然后跑 pytest 验证。") -> None:
        self.script = script
        self.review = review
        self.plan = plan
        self.i = 0
        self.calls: list[list[dict]] = []
        self.roles: list[str] = []

    def _system_of(self, messages) -> str:
        for m in messages:
            if m.get("role") == "system":
                return m.get("content") or ""
        return ""

    async def chat(self, messages, **kw):
        self.calls.append(messages)
        system = self._system_of(messages)

        if self._MARK_REVIEW in system:
            self.roles.append("review")
            return SimpleNamespace(text=json.dumps(
                self.review or {"pass": True, "problems": [], "must_fix": ""},
                ensure_ascii=False), model="fake", latency=0.0, usage={})

        if self._MARK_PLAN in system or self._MARK_PICK in system:
            self.roles.append("plan")
            return SimpleNamespace(text=self.plan, model="fake", latency=0.0, usage={})

        self.roles.append("coder")
        idx = min(self.i, len(self.script) - 1)
        self.i += 1
        text = self.script[idx]
        if VERBOSE:
            print(f"      [coder 第 {self.i} 轮] {text[:90]}")
        return SimpleNamespace(text=text, model="fake", latency=0.0, usage={})

    async def chat_json(self, messages, **kw):
        self.calls.append(messages)
        if self._MARK_REVIEW in self._system_of(messages):
            self.roles.append("review")
        return self.review or {"pass": True, "problems": [], "must_fix": ""}

    def feedback(self, marker: str) -> str:
        """把喂给模型的「工具结果」拼起来，方便断言引擎反馈得对不对。

        兼容两种回传格式：文本协议的 ``[工具名 结果]``，
        和原生 function calling 的 ``role=tool`` 消息（按 name 匹配）。
        """
        out = []
        for call in self.calls:
            for m in call:
                c = m.get("content") or ""
                if marker in c:
                    out.append(c)
                elif m.get("role") == "tool" and (m.get("name") or "") == marker:
                    out.append(c)
        return "\n".join(out)


def tool(**kw) -> str:
    return json.dumps(kw, ensure_ascii=False)


def real_exec(command: str, cwd: str) -> tuple[int, str]:
    """真的跑命令。验证这一步必须是真的，否则测不出兜底逻辑。"""
    try:
        p = subprocess.run(command, shell=True, cwd=cwd, capture_output=True,
                           timeout=120)
        out = (p.stdout or b"").decode("utf-8", "replace") + \
              (p.stderr or b"").decode("utf-8", "replace")
        return p.returncode, out.strip()
    except subprocess.TimeoutExpired:
        return 124, "超时"
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)


# ================================================================== 测试项目


BUGGY = '''"""一个小工具。"""


def add(a, b):
    return a - b          # 这里错了，应该是 a + b


def mul(a, b):
    return a * b
'''

TEST_FILE = '''from util import add, mul


def test_add():
    assert add(0, 0) == 0
    assert add(2, 3) == 5


def test_mul():
    assert mul(2, 3) == 6
'''


def make_project() -> Path:
    """造一个带真 bug、且有真测试的小项目。

    「有真测试」很重要 —— 验证那一步必须能真的跑起来，
    否则测的就只是「引擎会不会调 executor」。
    """
    d = Path(tempfile.mkdtemp(prefix="wda-code-"))
    (d / "util.py").write_text(BUGGY, encoding="utf-8")
    (d / "test_util.py").write_text(TEST_FILE, encoding="utf-8")
    (d / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    return d


# ================================================================== 用例


async def case_fix_bug() -> None:
    """正常路径：读 → 改 → 引擎自动验证 → 通过。"""
    section("1. 修一个真 bug（读 → 改 → 验证）")
    proj = make_project()
    try:
        before = (proj / "util.py").read_text(encoding="utf-8")
        ai = FakeAI([
            tool(tool="read_file", path="util.py"),
            # 模型不主动验证 —— 专门测引擎的兜底
            tool(tool="edit_file", path="util.py",
                 find="    return a - b          # 这里错了，应该是 a + b",
                 replace="    return a + b"),
            tool(tool="done", summary="把 add 里的减号改成了加号"),
        ])
        eng = CodingEngine(proj, ai=ai, executor=real_exec, effort="normal")
        res = await eng.run("util.py 里的 add 函数算错了，修一下")

        after = (proj / "util.py").read_text(encoding="utf-8")
        check("真的改了文件", "a + b" in after and "a - b" not in after)
        check("确实动了 util.py", "util.py" in res.touched, str(res.touched))
        check("引擎自己跑了验证（模型没主动跑）", bool(res.verify_output),
              res.verify_output.splitlines()[0][:60] if res.verify_output else "没跑")
        check("验证通过", res.verified)
        check("结论是成功", res.ok, res.summary[:80])

        # 再确认命令是真的执行过：pytest 应该能过。
        # 用 sys.executable 而不是 "python" —— PATH 里的 python 常常
        # 不是这个 venv，会报「No module named pytest」，
        # 那是测试脚本自己的问题，不是引擎的。
        rc, out = real_exec(f'"{sys.executable}" -m pytest -q --no-header', str(proj))
        check("项目测试真的能过（独立复核）", rc == 0, out.strip().splitlines()[-1][:60] if out else "")
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_verify_failure_repair() -> None:
    """验证失败后把真实错误交给模型，模型必须实际修复并再次验证。"""
    section("2. 验证失败 → 读取报错 → 自动修复 → 再验证")
    proj = make_project()
    try:
        ai = FakeAI([
            tool(tool="read_file", path="util.py"),
            tool(tool="edit_file", path="util.py",
                 find="def add(a, b):\n    return a - b          # 这里错了，应该是 a + b",
                 replace="def add(a, b):\n    return a * b"),
            tool(tool="done", summary="先改完，等待引擎验证"),
            # 修复轮收到真实 pytest 输出后，执行实际编辑，而不是只解释。
            tool(tool="read_file", path="test_util.py"),
            tool(tool="edit_file", path="util.py",
                 find="def add(a, b):\n    return a * b",
                 replace="def add(a, b):\n    return a + b"),
            tool(tool="done", summary="根据真实断言修复"),
        ])
        eng = CodingEngine(proj, ai=ai, executor=real_exec, effort="normal")
        res = await eng.run("先处理 add，再根据失败测试修复")
        feedback = ai.feedback("验证没有通过")
        check("修复轮收到真实验证输出", "AssertionError" in feedback or "failed" in feedback.lower(),
              feedback[:120].replace("\n", " "))
        check("验证失败后确实再次改文件", ai.i >= 5 and res.touched == ["util.py"])
        check("修复后重新验证", res.verified and res.verify_status == "passed",
              repr((res.verified, res.verify_status, res.verify_output[-300:])))
        check("修复任务明确完成", res.ok,
              repr((res.ok, res.summary, res.turns, ai.i)))
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_verify_catches_failure() -> None:
    """改错了必须被抓住 —— 这是最关键的断言。"""
    section("2. 改错东西时必须如实报失败")
    proj = make_project()
    try:
        ai = FakeAI([
            tool(tool="read_file", path="util.py"),
            # 把 mul 也改坏
            tool(tool="edit_file", path="util.py",
                 find="def mul(a, b):\n    return a * b",
                 replace="def mul(a, b):\n    return a + b"),
            tool(tool="done", summary="我改好了，肯定没问题"),
        ])
        eng = CodingEngine(proj, ai=ai, executor=real_exec, effort="normal")
        res = await eng.run("优化一下 mul")

        check("验证没通过", not res.verified)
        check("结论是失败（没被「我改好了」骗过去）", not res.ok)
        check("总结里点明了没通过验证", "验证" in res.summary, res.summary[:70])
        check("贴了真实报错", "assert" in res.verify_output or "FAIL" in res.verify_output,
              res.verify_output[:60].replace("\n", " "))
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_edit_mismatch() -> None:
    """find 对不上时要给出有用的提示，而不是干巴巴一句失败。"""
    section("3. edit 原文对不上 → 给出线索")
    proj = make_project()
    try:
        ai = FakeAI([
            tool(tool="edit_file", path="util.py",
                 find="    return a + b   # 我记错了，文件里没有这一行",
                 replace="    return a + b"),
            tool(tool="done", summary="改不了"),
        ])
        eng = CodingEngine(proj, ai=ai, executor=real_exec, effort="fast")
        await eng.run("修 add")

        feedback = ai.feedback("edit_file 结果")
        check("明确说了找不到", "找不到这段原文" in feedback)
        check("给了附近内容的线索", "return a - b" in feedback,
              feedback.splitlines()[-2][:60] if feedback else "没有线索")
        check("文件没被改坏", "a - b" in (proj / "util.py").read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_ambiguous_edit() -> None:
    """find 出现多次要拒绝 —— 猜错就是静默改错地方。"""
    section("4. 多处匹配 → 拒绝，不猜")
    proj = make_project()
    try:
        (proj / "dup.py").write_text("x = 1\nx = 1\nx = 1\n", encoding="utf-8")
        ai = FakeAI([
            tool(tool="edit_file", path="dup.py", find="x = 1", replace="x = 2"),
            tool(tool="done", summary="改不了"),
        ])
        eng = CodingEngine(proj, ai=ai, executor=real_exec, effort="fast")
        await eng.run("改 dup.py")

        feedback = ai.feedback("edit_file 结果")
        check("拒绝执行", "歧义" in feedback, feedback[:60].replace("\n", " ") if feedback else "")
        check("原文一行没动",
              (proj / "dup.py").read_text(encoding="utf-8") == "x = 1\nx = 1\nx = 1\n")
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_path_escape() -> None:
    """路径越界必须拦住 —— 模型给的路径是不可信的。"""
    section("5. 路径越界 → 拦住")
    proj = make_project()
    try:
        ws = Workspace(proj)
        for bad in ("../../etc/passwd", "..\\..\\windows\\win.ini", "/etc/hosts",
                    "C:/Windows/win.ini"):
            try:
                ws.resolve(bad)
                check(f"拦住 {bad}", False, "居然放过去了")
            except ValueError:
                check(f"拦住 {bad}", True)

        check("正常路径能解析", ws.resolve("util.py").exists())
        check("子目录能解析", ws.resolve("./sub/x.py").parent.name == "sub")
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_workspace_tools() -> None:
    """探路工具得准 —— 模型靠它们建立对项目的认识。"""
    section("6. 探路工具（repo map / grep / list / find）")
    proj = make_project()
    try:
        ws = Workspace(proj)
        m = ws.repo_map()
        check("repo map 列出文件", "util.py" in m and "test_util.py" in m)
        check("repo map 带规模信息", "Python" in m or "B)" in m)
        check("repo map 说清统计", "共" in m and "个文件" in m)

        g = ws.grep("def add")
        check("grep 命中定义", "util.py:4" in g, g.splitlines()[0][:60] if g else "")

        g2 = ws.grep("definitely_not_here_xyz")
        check("grep 没命中时说清楚", "没找到" in g2)

        ls = ws.list_dir("", depth=1)
        check("list_dir 列得出文件", "util.py" in ls)

        text, err = ws.read("util.py")
        check("read 带行号", not err and "1  " in text, text.splitlines()[0] if text else "")
        check("read 能定位到出错那行", "a - b" in text)

        # 二进制和不存在要给出明确说法，不能抛异常
        (proj / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        _, e2 = ws.read("a.png")
        check("二进制文件明确拒绝", "二进制" in e2, e2)
        _, e3 = ws.read("不存在.py")
        check("不存在的文件说清楚", "不存在" in e3, e3)
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_ignore_noise() -> None:
    """噪声目录不能被扫进来 —— 它们会挤掉真正该看的文件。"""
    section("7. 扫描跳过噪声目录")
    proj = make_project()
    try:
        for d in (".git", "node_modules", "__pycache__", ".venv"):
            (proj / d).mkdir()
            (proj / d / "junk.py").write_text("x=1", encoding="utf-8")
        ws = Workspace(proj)
        files = [f.rel for f in ws.scan().files]
        check("跳过 .git /.venv / node_modules / __pycache__",
              not any(any(s in f for s in (".git", "node_modules", "__pycache__", ".venv"))
                      for f in files), str(files))
        check("源码仍然在", "util.py" in files)
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_reviewer_catches_lies() -> None:
    """评审要能拦住「说了没做」。"""
    section("8. 评审拦截「说了没做」")
    proj = make_project()
    try:
        ai = FakeAI(
            script=[
                tool(tool="read_file", path="util.py"),
                tool(tool="edit_file", path="util.py",
                     find="    return a - b          # 这里错了，应该是 a + b",
                     replace="    return a + b"),
                tool(tool="done", summary="改好了"),
                # 评审说不通过之后，修复轮的剧本
                tool(tool="done", summary="这次真改好了"),
            ],
            review={"pass": False, "problems": ["没跑测试"],
                    "must_fix": "先跑一遍 pytest 再说话"},
        )
        eng = CodingEngine(proj, ai=ai, executor=real_exec, effort="max")
        res = await eng.run("修 add")
        check("评审被调用了", "评审" in " ".join(res.steps), str(res.steps))
        check("评审说不通过时会再改一轮",
              any("评审要求再改" in s for s in res.steps), str(res.steps[-3:]))
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_done_without_edit() -> None:
    """纯问答型任务（没动文件）不该被判失败。"""
    section("9. 回答型任务（不改文件）")
    proj = make_project()
    try:
        ai = FakeAI([
            tool(tool="read_file", path="util.py"),
            "这个项目就两个文件，util.py 里两个函数，test_util.py 里两个测试。",
            "没什么要改的。",
        ])
        eng = CodingEngine(proj, ai=ai, executor=real_exec, effort="fast")
        res = await eng.run("这个项目里有什么")
        check("没动文件时不算失败", not res.touched)
        check("给出结论就不算空手而归", res.ok or bool(res.summary), res.summary[:60])
        check("不会空跑满轮数", res.turns < 8, f"{res.turns} 轮")
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_config_detect() -> None:
    """验证命令要按项目类型自动挑。"""
    section("10. 验证命令自动探测")
    proj = make_project()
    try:
        eng = CodingEngine(proj, ai=FakeAI([""]), executor=real_exec, effort="fast")
        cmds = eng._detect_verify_cmds()
        # 没动过文件时不该瞎猜；动过之后按类型挑
        eng.box.touched = ["util.py"]
        cmds = eng._detect_verify_cmds()
        check("有 pytest.ini 时优先跑 pytest", cmds and "pytest" in cmds[0], str(cmds))

        (proj / "pytest.ini").unlink()
        (proj / "test_util.py").unlink()
        cmds2 = eng._detect_verify_cmds()
        check("没测试设施时退到语法检查",
              cmds2 and "compileall" in cmds2[0], str(cmds2))
    finally:
        shutil.rmtree(proj, ignore_errors=True)


def case_tool_parse() -> None:
    """工具调用解析要宽容 —— 模型经常不听话。"""
    section("11. 工具调用解析（宽容）")
    cases = [
        ('{"tool":"read_file","path":"a.py"}', "read_file", "裸 JSON"),
        ('```json\n{"tool":"grep","pattern":"x"}\n```', "grep", "围栏包裹"),
        ('我看看：{"tool":"list_files"} 就这样', "list_files", "混在文字里"),
        ('{"tool":"run","command":"ls -la"}', "run", "带参数"),
    ]
    for raw, want, label in cases:
        c = parse_tool_call(raw)
        check(f"解析：{label}", c is not None and c.tool == want,
              c.tool if c else "没解析出来")

    check("普通对话不被误判成工具", parse_tool_call("你好啊，今天怎么样") is None)
    check("空输入不炸", parse_tool_call("") is None)
    check("坏 JSON 不炸", parse_tool_call('{"tool":') is None)


async def case_routing() -> None:
    """路由判据要准 —— 误判会把办公任务抢走。"""
    section("12. 代码优先的路由判据")
    from wda.modes.coding.handler import looks_like_code

    yes = ["改一下 wda/app.py", "这个函数报错了，修一下", "写个 Python 脚本",
           "跑一下 pytest", "重构这个模块", "git 提交一下"]
    no = ["把销售表按地区汇总", "截个屏", "看看桌面上有什么", "根据大纲做一份 PPT",
          "我心情不好", "今天天气不错"]
    for t in yes:
        check(f"判为代码：{t}", looks_like_code(t))
    for t in no:
        check(f"不算代码：{t}", not looks_like_code(t))


async def case_async_budget() -> None:
    section("13. 异步派发、线程 offload、读取额度")
    import threading
    from unittest.mock import patch
    from wda.coding.tools import ToolCall, ToolResult
    proj = make_project()
    try:
        seen = []
        async def execute(cmd, cwd):
            await asyncio.sleep(0)
            seen.append((cmd, cwd))
            return 0, "真的 await 了"
        eng = CodingEngine(proj, ai=FakeAI([tool(tool="done")]), executor=execute,
                           max_file_reads=1)
        r = await eng._dispatch(ToolCall("run", {"command": "echo fixture", "cwd": "."}))
        check("async run 已等待且返回 ToolResult", isinstance(r, ToolResult) and r.ok and len(seen) == 1)
        check("run 保持目标项目 cwd", seen[0][1] == str(proj.resolve()))
        r = await eng._dispatch(ToolCall("run", {"command": "echo fixture", "cwd": "../"}))
        check("越界 cwd 拒绝而非回落项目", not r.ok and len(seen) == 1)
        original = eng.ws.read
        with patch.object(eng.ws, "read", wraps=original) as rd:
            await eng._dispatch(ToolCall("read_file", {"path": "util.py"}))
            r = await eng._dispatch(ToolCall("read_file", {"path": "util.py"}))
            check("额度在读取前拦截", not r.ok and rd.call_count == 1)
            eng.ai = FakeAI([tool(tool="read_file", path="util.py"), tool(tool="done")])
            await eng._fix_once("任务", [], "", "修复")
            check("修复轮共用读取额度", rd.call_count == 1)
        main_thread = threading.get_ident()
        threads = []
        for name, args in [("list_files", {}), ("grep", {"pattern": "add"}),
                           ("find_files", {}), ("write_file", {"path": "fresh.py", "content": "x=1\n"}),
                           ("edit_file", {"path": "fresh.py", "find": "x=1", "replace": "x=2"}),
                           ("delete_file", {"path": "fresh.py"})]:
            # resolve/scan/list_dir 都在相应工具的工作线程执行。
            attr = {"find_files": "scan", "list_files": "list_dir", "grep": "grep"}.get(name, "resolve")
            original = getattr(eng.ws, attr)
            def traced(*a, _fn=original, **kw):
                threads.append(threading.get_ident())
                return _fn(*a, **kw)
            with patch.object(eng.ws, attr, side_effect=traced):
                r = await eng.box.run(ToolCall(name, args))
            check(f"{name} 文件操作离开事件循环", r.ok and threads and all(t != main_thread for t in threads))
            threads.clear()
        def sync_exec(cmd, cwd):
            threads.append(threading.get_ident())
            return 0, "完成"
        with patch.object(eng.box, "authorize"):
            eng.executor = sync_exec
            await eng._safe_exec("echo fixture", str(proj))
            check("同步命令执行器 offload", threads == [threads[0]] and threads[0] != main_thread)
            async def slow(cmd, cwd):
                await asyncio.sleep(5)
                return 0, ""
            eng.executor = slow
            eng.verify_timeout = .01
            rc, out = await eng._safe_exec("echo fixture", str(proj))
            check("配置超时生效且不是通过", rc == 124 and "未完成" in out)
            eng.executor = lambda cmd, cwd: (None, "缺少退出码")
            eng.verify_timeout = 17
            rc, _ = await eng._safe_exec("echo fixture", str(proj))
            check("执行器无有效 rc 拒绝成功", rc == 125)
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_apply_patch() -> None:
    """Codex 风格多文件补丁：原子校验、版本记录和失败不落盘。"""
    section("14. Codex 风格多文件补丁")
    from wda.coding.tools import ToolCall
    proj = make_project()
    try:
        (proj / "extra.py").write_text("value = 1\n", encoding="utf-8")
        patch = """*** Begin Patch
*** Update File: util.py
@@
 def add(a, b):
-    return a - b          # 这里错了，应该是 a + b
+    return a + b
*** Add File: added.py
+def ok():
+    return True
*** End Patch"""
        eng = CodingEngine(proj, ai=FakeAI([tool(tool="done")]), executor=real_exec, effort="fast")
        result = await eng.box.run(ToolCall("apply_patch", {"patch": patch}))
        check("多文件补丁成功", result.ok and set(result.touched) == {"util.py", "added.py"}, result.text)
        check("补丁修改内容正确", "return a + b" in (proj / "util.py").read_text(encoding="utf-8"), result.text)
        check("补丁新增文件正确", (proj / "added.py").is_file() and "return True" in (proj / "added.py").read_text(encoding="utf-8"), result.text)
        check("补丁历史完整", len(eng.box.history.records()) == 2, result.text)

        before = (proj / "util.py").read_bytes()
        bad = """*** Begin Patch
*** Update File: util.py
@@
-不存在的原文
+不应该落盘
*** Update File: extra.py
@@
-value = 1
+value = 2
*** End Patch"""
        result = await eng.box.run(ToolCall("apply_patch", {"patch": bad}))
        check("坏补丁拒绝", not result.ok)
        check("坏补丁不产生部分写入", (proj / "util.py").read_bytes() == before and (proj / "extra.py").read_text(encoding="utf-8") == "value = 1\n")

        traversal = "*** Begin Patch\n*** Update File: ../outside.py\n@@\n+x\n*** End Patch"
        result = await eng.box.run(ToolCall("apply_patch", {"patch": traversal}))
        check("补丁路径越界拒绝", not result.ok and "非法文件路径" in result.text)
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_raw_integrity() -> None:
    section("15. 全读上限、编码和原子编辑保护")
    from unittest.mock import patch
    from wda.coding.tools import ToolCall
    from wda.coding.workspace import MAX_FILE_BYTES
    proj = make_project()
    try:
        eng = CodingEngine(proj, ai=FakeAI([""]))
        p = proj / "crlf.py"
        original = b"x=1\r\n# tail\r\n"
        p.write_bytes(original)
        text, err = eng.ws.read_raw("crlf.py")
        check("read_raw 保留换行和文件尾", not err and text.encode() == original)
        r = await eng.box.run(ToolCall("edit_file", {"path": p.name, "find": "x=1", "replace": "x=2"}))
        check("精确编辑不重写 CRLF 和尾换行", r.ok and p.read_bytes() == original.replace(b"1", b"2"))
        large = proj / "large.py"
        raw = b"x=1\n" + b"#" * MAX_FILE_BYTES + b"TAIL"
        large.write_bytes(raw)
        text, err = eng.ws.read_raw(large.name)
        check("大文件全读明确拒绝且不返回截断数据", not text and "上限" in err)
        r = await eng.box.run(ToolCall("edit_file", {"path": large.name, "find": "x=1", "replace": "x=2"}))
        check("大文件编辑失败保留尾部全部字节", not r.ok and large.read_bytes() == raw)
        p.write_bytes(b"\xff\xfeBAD")
        r = await eng.box.run(ToolCall("edit_file", {"path": p.name, "find": "BAD", "replace": "NEW"}))
        check("未知编码拒绝转码破坏", not r.ok and p.read_bytes() == b"\xff\xfeBAD")
        p.write_bytes(original)
        with patch("wda.coding.workspace.os.replace", side_effect=OSError("模拟磁盘失败")):
            r = await eng.box.run(ToolCall("edit_file", {"path": p.name, "find": "x=1", "replace": "x=2"}))
        check("原子替换失败保留原文件", not r.ok and p.read_bytes() == original)
        try:
            eng.ws.write_atomic(p.name, "x=3", expected="过期内容")
            blocked = False
        except ValueError:
            blocked = True
        check("并发内容变化拒绝覆盖", blocked and p.read_bytes() == original)
        try:
            eng.ws.write_atomic(p.name, "新文件", expected=None)
            blocked = False
        except OSError:
            blocked = True
        check("创建文件不覆盖竞态中新出现的文件", blocked and p.read_bytes() == original)
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_verify_truth() -> None:
    section("16. 验证真实性和多语言命令")
    proj = make_project()
    try:
        eng = CodingEngine(proj, ai=FakeAI([""]), executor=lambda cmd, cwd: (0, "ok"))
        passed, out = await eng._verify()
        check("无命令不可判验证通过", not passed and "未完成" in out)
        eng.box.touched = ["util.py"]
        calls = []
        def env_failure(cmd, cwd):
            calls.append(cmd)
            return (1, "No module named pytest") if "pytest" in cmd else (0, "")
        eng.executor = env_failure
        passed, out = await eng._verify()
        check("pytest 环境失败不能冒充测试通过", not passed and eng.verify_status == "incomplete")
        check("环境失败不要求修改正确代码", "不能据此判定代码改坏" in out)
        env_ai = FakeAI([tool(tool="edit_file", path="util.py", find="return a - b", replace="return a + b"),
                         tool(tool="done", summary="完成")],
                        review={"pass": False, "problems": [], "must_fix": "请继续改代码"})
        env_eng = CodingEngine(proj, ai=env_ai, executor=env_failure, effort="max")
        env_res = await env_eng.run("修复")
        check("环境未完成状态传递到结果和展示", not env_res.ok and env_res.verify_status == "incomplete"
              and "验证" in env_res.render() and "未完成" in env_res.render(),
              repr((env_res.ok, env_res.verify_status, env_res.summary, env_res.render(), env_ai.i)))
        check("环境失败不进入评审修复轮", env_ai.i == 2)
        eng.executor = lambda cmd, cwd: (5, "no tests ran")
        passed, out = await eng._verify()
        check("pytest 未收集到测试是未完成", not passed and eng.verify_status == "incomplete")
        eng.executor = lambda cmd, cwd: (1, "AssertionError: 1 != 2")
        passed, out = await eng._verify()
        check("真实断言失败仍是代码验证失败", not passed and eng.verify_status == "failed")
        (proj / "pytest.ini").unlink()
        (proj / "test_util.py").unlink()
        (proj / "pyproject.toml").write_text("[project]\nname='fixture'", encoding="utf-8")
        check("只有 pyproject 不臆造 pytest 测试", all("pytest" not in c for c in eng._detect_verify_cmds()))
        for name, data in [("a.js", "let a=1;"), ("b.mjs", "let b=2;"), ("data.json", "{}"), ("a.ts", "let n: number=1;")]:
            (proj / name).write_text(data, encoding="utf-8")
        (proj / "package.json").write_text('{"scripts":{"build":"node a.js"}}', encoding="utf-8")
        eng.box.touched = ["a.js", "b.mjs"]
        cmds = eng._detect_verify_cmds()
        check("package 没有 test script 不运行 npm test", not any("npm test" in c for c in cmds))
        check("JS 多文件逐一检查", len(cmds) == 2 and "a.js" in cmds[0] and "b.mjs" in cmds[1])
        (proj / "package.json").write_text('{"scripts":{"test":"node a.js"}}', encoding="utf-8")
        check("package 存在 test script 才运行 npm test", "npm test --silent" in eng._detect_verify_cmds())
        eng.box.touched = ["util.py", "data.json"]
        cmds = eng._detect_verify_cmds()
        json_cmds = [c for c in cmds if "json.loads" in c]
        check("JSON 只检查 JSON 不误拿 touched 首项", len(json_cmds) == 1 and "data.json" in json_cmds[0] and "util.py" not in json_cmds[0])
        check("混合语言不漏 Python 检查", any("compileall" in c for c in cmds))
        (proj / "package.json").unlink()
        eng.box.touched = ["a.ts"]
        passed, out = await eng._verify()
        check("TS 无验证器不假过", not passed and "验证器" in out)
        venv = proj / ".venv" / "Scripts"
        venv.mkdir(parents=True)
        (venv / "python.exe").write_bytes(b"fixture-only")
        seen = []
        eng.executor = lambda cmd, cwd: (seen.append((cmd, cwd)) or (0, "ok"))
        await eng._safe_exec("python -m pytest", str(proj))
        check("目标虚拟环境解释器优先", str((venv / "python.exe").resolve()).lower() in seen[0][0].lower())
        eng.executor = None
        passed, out = await eng._verify()
        check("无执行器明确未完成", not passed and "执行器" in out)
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_review_truth() -> None:
    section("17. 评审失败、重新评审与完整 diff")
    proj = make_project()
    try:
        edits = [tool(tool="edit_file", path="util.py", find="return a - b", replace="return a + b"),
                 tool(tool="done", summary="完成")]
        for label, verdict in [("拒绝", {"pass": False, "problems": [], "must_fix": "仍未完成"}),
                               ("字符串 pass", {"pass": "false", "problems": [], "must_fix": ""}),
                               ("缺字段", {}), ("非对象", [])]:
            class ReviewAI(FakeAI):
                async def chat_json(self, messages, **kw):
                    return verdict
            (proj / "util.py").write_text(BUGGY, encoding="utf-8")
            eng = CodingEngine(proj, ai=ReviewAI(edits), executor=lambda cmd, cwd: (0, "通过"), effort="max")
            res = await eng.run("修复")
            check(f"评审{label}影响最终 ok", not res.ok)
        class FailedReview(FakeAI):
            async def chat_json(self, messages, **kw):
                raise RuntimeError("模拟服务失败")
        (proj / "util.py").write_text(BUGGY, encoding="utf-8")
        eng = CodingEngine(proj, ai=FailedReview(edits), executor=lambda cmd, cwd: (0, "通过"), effort="max")
        res = await eng.run("修复")
        check("评审调用异常不可默许通过", not res.ok and "调用失败" in res.summary)
        (proj / "util.py").write_text(BUGGY, encoding="utf-8")
        (proj / "deep.py").write_text("# filler\n" * 120 + "value = 1\n", encoding="utf-8")
        class RetryAI(FakeAI):
            async def chat_json(self, messages, **kw):
                self.calls.append(messages)
                self.roles.append("review")
                count = self.roles.count("review")
                return {"pass": count > 1, "problems": [], "must_fix": "还需改 deep.py" if count == 1 else ""}
        ai = RetryAI(edits + [tool(tool="edit_file", path="deep.py", find="value = 1", replace="value = 2"), tool(tool="done")])
        eng = CodingEngine(proj, ai=ai, executor=lambda cmd, cwd: (0, "通过"), effort="max")
        res = await eng.run("修复")
        check("修复后必须重新评审", ai.roles.count("review") == 2 and res.ok)
        check("修复轮新增 touched 完整同步", set(res.touched) == {"util.py", "deep.py"})
        payload = ai.calls[-1][-1]["content"]
        check("评审使用真实 diff 含删除和新增行", "-value = 1" in payload and "+value = 2" in payload)
        check("评审覆盖80行之后的修改", "@@ -" in payload and "deep.py" in payload)
        for label in ("调用异常", "格式错误"):
            (proj / "util.py").write_text(BUGGY, encoding="utf-8")
            (proj / "deep.py").write_text("value = 1\n", encoding="utf-8")
            class InterruptedAI(RetryAI):
                async def chat(self, messages, **kw):
                    if self._MARK_CODER in self._system_of(messages) and self.i >= 3:
                        if label == "调用异常":
                            raise RuntimeError("模拟修复轮中断")
                        return SimpleNamespace(text="无法继续")
                    return await super().chat(messages, **kw)
            ai = InterruptedAI(edits + [tool(tool="edit_file", path="deep.py", find="value = 1", replace="value = 2")])
            verified_contents = []
            def record_verify(cmd, cwd):
                verified_contents.append((proj / "deep.py").read_text(encoding="utf-8"))
                return 0, "通过"
            eng = CodingEngine(proj, ai=ai, executor=record_verify, effort="max")
            res = await eng.run("修复")
            check(f"修复轮{label}后重新验证落盘内容", len(verified_contents) == 2
                  and "value = 2" in verified_contents[-1])
            check(f"修复轮{label}后重新评审且不报完成", ai.roles.count("review") == 2
                  and not res.ok and "修复轮未完成" in res.summary)
            check(f"修复轮{label}保留完整 touched", set(res.touched) == {"util.py", "deep.py"})
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_security_handler() -> None:
    section("18. 生产安全闸门与 handler 接线")
    from unittest.mock import patch
    from wda.security import SecurityGate, BlockedError
    from wda.coding.tools import ToolCall
    from wda.modes.coding.handler import CodingMode, _command_result
    from wda.schemas import Risk
    proj = make_project()
    try:
        gate = SecurityGate()
        check("覆盖动作必须二次确认", gate.classify("fs.overwrite") is Risk.HIGH)
        # >> 2026-10-13 改：这条测试的前提变了 <<
        # 用户要求「删除、命令、杀进程别每次都问」，所以 cmd.run
        # 已经不在确认清单里 —— 原来那个 `authorize_coding("cmd.run")`
        # 的写法已经不成立，会直接放行，测的就不是原来那件事了。
        #
        # 现在要验的是**同一个原理在还在清单里的动作上依然成立**：
        # 声明「是只读」不能绕过确认。
        # 用 overwrite_file（覆盖文件，永远免不了）来验。
        for cmd in ["python -c \"print(1)\"", "python -m pytest", "npm test", "echo ok & python x.py"]:
            with patch.object(gate, "check_profile"), patch.object(gate, "is_readonly_command", return_value=True):
                try:
                    gate.authorize_coding("fixture", "fs.overwrite", {"command": cmd, "cwd": str(proj)})
                    denied = False
                except BlockedError:
                    denied = True
            check(f"不把命令或测试当只读：{cmd}", denied,
                  "声明只读不能绕过二次确认")

        # 另外单独验一条：不可逆命令不管配置怎么配都要问
        # （用户原话：格式化磁盘这种必须问）
        orig_set = set(gate._confirm_set)
        gate._confirm_set = set()      # 模拟「开完全访问」
        try:
            for c in ["format C:", "diskpart", "clean all", "shutdown /s"]:
                r = gate.classify("cmd.run", {"command": c})
                check(f"开完全访问后「{c}」仍要问", r is Risk.HIGH,
                      "用户明确要求：格式化磁盘这种永远要问")
            r_ok = gate.classify("cmd.run", {"command": "ipconfig"})
            check("开完全访问后 ipconfig 不问", r_ok is Risk.SAFE)
        finally:
            gate._confirm_set = orig_set
        ai = FakeAI([tool(tool="edit_file", path="util.py", find="return a - b", replace="return a + b"), tool(tool="done", summary="完成")])
        called = []
        eng = ProductionCodingEngine(proj, ai=ai, executor=lambda c, d: (called.append(c) or (0, "ok")), effort="fast")
        with patch("wda.security.get_gate", return_value=gate), patch.object(gate, "check_profile"):
            res = await eng.run("修复")
            check("未确认编辑原文件不动且不报完成", not res.ok and (proj / "util.py").read_text(encoding="utf-8") == BUGGY)
            r = await eng.box.run(ToolCall("write_file", {"path": "util.py", "content": "覆盖"}))
            check("未确认整文件覆盖被安全闸门拦截", not r.ok and "二次确认" in r.text)
            # >> 2026-10-13 改：删除不再需要确认 <<
            # 用户原话：「删除，命令，杀进程，永远可以问，永远不用问，
            #      除非是很高压的，比如说格式化某个磁盘这种。」
            #
            # 前提是删除**可恢复** —— 现在 delete_file 走回收站
            # （wda/modes/system/desktop_ops.py 的 RECYCLE_DIR）。
            # 原来这条断言守的是「删除不可逆所以要问」，
            # 而那个前提已经不成立了，继续断言就是在守护一个不存在的要求。
            #
            # 现在要验的是**该拦的仍然拦**：越界删除照样要被 screen_delete_path 挡住。
            # >> 这里原来没 await，测的一直是「协程对象存在」<<
            # ToolBox.run 是 async 的，忘了 await 就得到一个 coroutine，
            # 它当然「没抛异常」，于是断言永远失败 —— 而代码是对的。
            # **await 漏了，断言测的就不是被测对象。**
            _r = await eng.box.run(ToolCall("delete_file", {"path": "../../../etc/passwd"}))
            check("越界删除仍然被挡住", not _r.ok,
                  f"实际：{(getattr(_r, 'text', '') or '')[:80]}")
            check("越界删除给了清楚的原因",
                  "不在当前项目内" in (getattr(_r, "text", "") or ""),
                  "用户看到的是原因，不是费解的 IO 错误")
            # >> 命令不再需要确认，但 cwd 那道锁必须还在 <<
            # 用户要求「命令别每次问」。所以验的换成了真正还成立的东西：
            # 验证命令**只能跑在目标项目里**。
            # 这一步之前是「authorize 拦住它」，现在 authorize 已经放行了 ——
            # 如果不换断言，就等于把「验证只能在项目内跑」这个安全垫丢了。
            # >> 这里原来写成 `not called`，是错的 <<
            # 上一行刚跑过一次项目内验证，called 已经非空了，
            # 后面再拿它判断「没执行」永远不成立。
            # 正确做法：**记下基准**，看之后有没有变多。
            import tempfile as _tf
            _outside = Path(_tf.mkdtemp())
            _n0 = len(called)
            with patch.object(eng.box, "authorize"):
                rc, out = await eng._safe_exec("python -m pytest", str(proj))
                check("项目内验证可以跑（命令不再拦确认）", rc == 0, f"rc={rc} {out[:60]}")
                check("项目内验证真的执行了", len(called) > _n0)

                _n1 = len(called)
                rc2, out2 = await eng._safe_exec("python -m pytest", str(_outside))
                check("**项目外的命令仍然不执行**（cwd 锁还在）",
                      rc2 != 0 and len(called) == _n1, f"rc={rc2} {out2[:60]}")

                _n2 = len(called)
                rc3, out3 = await eng._safe_exec("python -m pytest", ".")
                check("相对路径的 cwd 不执行",
                      rc3 != 0 and len(called) == _n2, f"rc={rc3} {out3[:60]}")
        check("拒绝不产生丢参数的 pending", not gate._pending)
        for label, op in [("缺失", SimpleNamespace(ok=True, text="ok", data={})),
                          ("格式错", SimpleNamespace(ok=True, text="退出码 unknown", data={})),
                          ("状态矛盾", SimpleNamespace(ok=False, text="退出码 0", data={}))]:
            rc, _ = _command_result(op)
            check(f"命令返回码{label}不当0", rc != 0)
        rc, _ = _command_result(SimpleNamespace(ok=True, text="退出码 0\n输出", data={}))
        check("有效退出码0保留成功", rc == 0)
        rc, _ = _command_result(SimpleNamespace(ok=False, text="失败", data={"returncode": 7}))
        check("结构化非零退出码优先", rc == 7)
        mode = CodingMode()
        cfg = SimpleNamespace(coding=SimpleNamespace(effort="fast", max_file_reads=3, verify_timeout=17))
        ctx = SimpleNamespace(text="代码", cfg=cfg, msg=SimpleNamespace(sender="fixture", session_key="fixture"),
                              session=SimpleNamespace(context_file="", last_files=[], history=[]))
        spaces = SimpleNamespace(dir=lambda slug: proj / "empty", active_slug=lambda uid: "default")
        (proj / "empty").mkdir()
        with patch("wda.modes.coding.handler.get_spaces", return_value=spaces), \
             patch("wda.modes.coding.handler.ROOT", proj):
            # >> 这条断言 2026-10-13 改了，说清为什么 <<
            # 原来断言「四档线索全落空 → 返回 None」。
            # 用户反馈「访问权限到现在没加上」——
            # 真因不是权限被拦，是**根本选不出项目**，
            # 界面显示「未选择代码工作区」，用户理解成「没权限」。
            #
            # 现在最后一档回落 ROOT（程序自己所在的项目）。
            # **这不是 cwd**：Agent 可能从任意目录启动，
            # 用 cwd 会去改一个毫不相关的项目；
            # ROOT 是确定的，猜错概率是零。安全性不同。
            #
            # 所以这里要验的是「**绝不**返回 cwd」，
            # 而不是「一定要返回 None」。
            got = mode._pick_root(ctx, "fixture")
            check("无上下文时不用 cwd（安全边界）",
                  got is None or got != Path.cwd(),
                  f"返回了 cwd：{got}")
            #>> 这里 2026-10-16 又改了，说清为什么<<
            # 原来断言「返回 None」。而现在 `配置.yaml` 里有
            # `coding.project_root` 指向一个真实目录 ——
            # 那正是用户该配的东西，配了之后**就该用它**，不是返回 None。
            #
            # 所以判据从「必须是 None」改成「**存在且真实存在**」：
            # 要验的本来是「别给我一个根本不存在的路径」。
            # 断言跟配置走，不写死某个时刻的状态。
            check("无上下文时也不是不存在的路径",
                  got is not None and Path(got).exists(),
                  f"返回了 {got} —— 配置里的 project_root 配了吗，目录还在吗")
            ctx.session.context_file = str(proj)
            check("上下文保持选定项目", mode._pick_root(ctx, "fixture") == proj.resolve())
        with patch("wda.modes.coding.handler.get_ai", return_value=FakeAI([tool(tool="done", summary="回答")])), \
             patch("wda.modes.coding.handler.profile_block", return_value=""), \
             patch("wda.coding.CodingEngine", wraps=ProductionCodingEngine) as constructor:
            await mode.handle(ctx)
            kw = constructor.call_args.kwargs
            check("handler 传递 max_file_reads", kw["max_file_reads"] == 3)
            check("handler 传递 verify_timeout", kw["verify_timeout"] == 17)
        with patch("wda.security.get_gate", return_value=gate), patch.object(gate, "check_profile"), \
             patch("wda.modes.system.desktop_ops.run_command") as run:
            # >> 同样换成「cwd 锁还在」这条 <<
            # 注意 run 是 MagicMock，它的 .text 也是 MagicMock ——
            # `_command_result` 里那句 `(res.text or "")` 会被它绕过，
            # 于是 re.match 收 MagicMock 抛 TypeError（真实 bug，已修）。
            # 这里给 run 配上真的返回值，不然测的就不是执行器而是被替身。
            run.return_value = SimpleNamespace(
                ok=True, text="退出码 0\n全部通过", data={"returncode": 0})
            executor = mode._make_executor(ctx, "fixture")
            from wda.security import NeedConfirmError
            command = "python -m pytest"
            try:
                await asyncio.to_thread(executor, command, str(proj))
                asked = False
            except NeedConfirmError:
                asked = True
            check("handler 执行器无授权标记时要求确认", asked and not run.called)
            executor._coding_authorized_call = ("_coding_authorized_call", command, str(proj))
            rc, out = await asyncio.to_thread(executor, command, str(proj))
            check("handler 执行器接受引擎的精确授权标记",
                  rc == 0 and run.called, f"rc={rc} {out[:60]}")
            del executor._coding_authorized_call

            import tempfile as _tf2
            _out2 = Path(_tf2.mkdtemp())
            _run_n = run.call_count
            rc2, out2 = await asyncio.to_thread(executor, command, str(_out2))
            check("**handler 执行器拒绝项目外的 cwd**",
                  rc2 != 0 and run.call_count == _run_n, f"rc={rc2} {out2[:60]}")
        with patch("wda.security.get_gate", return_value=gate), patch.object(gate, "authorize_coding"), \
             patch("wda.modes.system.desktop_ops.run_command", return_value=SimpleNamespace(ok=True, text="退出码 0", data={})) as run:
            executor = mode._make_executor(ctx)
            await asyncio.to_thread(executor, "echo fixture", str(proj))
            check("执行器保留精确 cwd 和 timeout", run.call_args.kwargs == {"command": "echo fixture", "cwd": str(proj), "timeout": 17})
    finally:
        shutil.rmtree(proj, ignore_errors=True)


# ================================================================== 主


def case_multilang_verify() -> None:
    """多语言验证覆盖 —— 只有 Python 能验，等于这个能力只对一种项目有效。

    这组断言锁的是三件事：
      1. 认得的后缀要给出**对应语言**的检查命令（不是一律 compileall）
      2. 工具不在 PATH 上时**不许生成命令** —— 否则报出来的是
         「不是内部或外部命令」，模型会以为是自己代码改坏了
      3. 文档/资源文件不该被算成「未覆盖源码」
    """
    section("20. 多语言验证覆盖")
    from wda.coding import verify as V

    # ---- 1. 认得的后缀给出对应语言的命令
    import shutil
    got = {suf: V.check_for(f"a{suf}", Path.cwd())[0]
           for suf in (".py", ".js", ".go", ".c", ".php", ".rb", ".sh")}
    check("Python 用 compileall", got[".py"] and "compileall" in got[".py"], str(got[".py"]))
    check("JS 用 node --check", got[".js"] and "node --check" in got[".js"], str(got[".js"]))
    if shutil.which("bash"):
        check("有 bash 时 Shell 用 bash -n",
              got[".sh"] and "bash -n" in got[".sh"], str(got[".sh"]))
    else:
        cmd, reason = V.check_for("a.sh", Path.cwd())
        check("没装 bash 时 Shell 不给命令", cmd is None, str(cmd))
        check("没装 bash 时 Shell 给出原因",
              bool(reason) and "bash" in reason, str(reason))

    # 这几个要看本机装没装工具链。**断言要跟着环境走** ——
    # 写死「一定有命令」的话，在没装 Go 的机器上会一直红，
    # 红久了就没人看自测了，那比不测更糟。
    for suf, tool, expect in ((".go", "gofmt", "gofmt"), (".c", "gcc", "gcc"),
                              (".php", "php", "php -l"), (".rb", "ruby", "ruby -c")):
        if shutil.which(tool):
            check(f"{suf} 用 {expect}", got[suf] and expect in got[suf], str(got[suf]))
        else:
            cmd, reason = V.check_for(f"a{suf}", Path.cwd())
            check(f"没装 {tool} 时 {suf} 不给命令", cmd is None, str(cmd))
            check(f"没装 {tool} 时 {suf} 给出原因", bool(reason) and tool in reason, str(reason))

    # ---- 2. 没有工具就归 uncovered，**不许**编出命令
    if not shutil.which("gofmt"):
        cmd, reason = V.check_for("main.go", Path.cwd())
        check("缺 gofmt 时不给命令", cmd is None, str(cmd))
        check("缺 gofmt 时给出原因", bool(reason) and "gofmt" in reason, str(reason))
    else:
        check("有 gofmt 时给命令（走通）",
              bool(V.check_for("main.go", Path.cwd())[0]))

    # ---- 3. 认得但没有检查器的语言（TypeScript 无本地 typescript 时）
    cmd, reason = V.check_for("a.ts", Path.cwd())
    check("无本地 tsc 时 TS 不假装能验", cmd is None or "tsc" in str(cmd), str(cmd))
    check("TS 给出可读原因", cmd is not None or bool(reason), str(reason))

    # ---- 4. 文档/资源不算「未覆盖源码」
    for name in ("README.md", "notes.txt", "a.yaml", "logo.png"):
        cmd, reason = V.check_for(name, Path.cwd())
        check(f"{name} 不需要验证", cmd is None and reason is None, f"{cmd} {reason}")

    # ---- 5. 项目级构建检查：有 go.mod 才给 go build
    proj = Path(tempfile.mkdtemp(prefix="wda-code-"))
    try:
        cmds, cov = V.build_cmds(proj, ["main.go"], {})
        check("没 go.mod 时不生成 go build", not cmds, str(cmds))
        (proj / "go.mod").write_text("module x\n\ngo 1.21\n", encoding="utf-8")
        cmds, cov = V.build_cmds(proj, ["main.go"], {})
        if shutil.which("go"):
            check("有 go.mod 时用 go build 验", cmds and "go" in cmds[0], str(cmds))
            check("Go 被标记为已覆盖", ".go" in cov, str(cov))
        else:
            check("没装 go 时不生成命令（不误判成代码错）", not cmds, str(cmds))
    finally:
        shutil.rmtree(proj, ignore_errors=True)


def case_lint_detect() -> None:
    """lint 层 —— 语法检查证明不了「改对了」，静态分析才能。"""
    section("21. lint 层验证")
    from wda.coding import verify as V

    proj = Path(tempfile.mkdtemp(prefix="wda-code-"))
    try:
        cmds, cov = V.lint_cmds(proj, {".py"}, {})
        if cmds:
            check("Python 有 lint 命令时能挂上 F 类规则",
                  any("ruff" in c or "flake8" in c for c in cmds), str(cmds))
            check("Python 被 lint 覆盖", ".py" in cov, str(cov))
        else:
            # 没装 ruff/flake8 也不能瞎编命令
            check("没装 lint 工具时不生成命令", not cmds, str(cmds))

        # 项目自己配了 ruff → 用项目配置，不带 --select F
        (proj / "pyproject.toml").write_text(
            "[tool.ruff]\nline-length = 100\n", encoding="utf-8")
        cmds2, _ = V.lint_cmds(proj, {".py"}, {})
        if cmds2:
            check("项目配了 ruff 就不用默认 F 类", "--select F" not in cmds2[0], cmds2[0])

        # JS 没有 eslint 配置就不该跑 eslint（会报一堆无关告警）
        (proj / "package.json").write_text('{"scripts":{"test":"jest"}}', encoding="utf-8")
        cmds3, cov3 = V.lint_cmds(proj, {".js"}, {})
        check("无 eslint 配置时不跑 eslint",
              not any("eslint" in c for c in cmds3), str(cmds3))
    finally:
        shutil.rmtree(proj, ignore_errors=True)


def case_verify_truth_no_fake_pass() -> None:
    """没有验证器时，必须报「未完成」，绝不能报「通过」。"""
    section("22. 无验证器时不许假通过")
    proj = Path(tempfile.mkdtemp(prefix="wda-code-"))
    try:
        # 一个纯 Java 项目：没有 pom.xml，本机大概率也没有 mvn
        (proj / "Main.java").write_text("public class Main {}\n", encoding="utf-8")
        eng = CodingEngine(proj, ai=FakeAI([""]), executor=real_exec, effort="fast")
        eng.box.touched = ["Main.java"]
        eng._detect_verify_cmds()
        # 关键：要么有真命令，要么明确归 uncovered —— 不能两者都没有
        has_cmd = True
        try:
            cmds = eng._detect_verify_cmds()
            has_cmd = bool(cmds)
        except Exception:
            has_cmd = False
        uncovered = bool(eng._verify_uncovered)
        check("要么真验证、要么如实说未覆盖", has_cmd or uncovered,
              f"cmds={cmds} uncovered={eng._verify_uncovered}")
    finally:
        shutil.rmtree(proj, ignore_errors=True)


async def case_mcp_switch_is_two_way() -> None:
    """MCP 开关必须是双向的：关掉的 server 还得能被开回来。

    这条锁的是一个真实缺陷：`load_config` 以前只把 enabled 的
    server 装进内存，于是面板上一点「关闭」，这个 server 就从
    清单里消失 —— 开关变成了单向门，用户再也没法把它打开。

    附带锁一条：关掉的不能被 `discover` / `call` 真连上，
    否则「已关闭」只是个界面上的说法。
    """
    section("23. MCP 开关必须双向")
    from wda import mcp as mcpmod

    cfg = mcpmod.MCPServerConfig.from_dict("关掉的那个", {
        "command": "echo", "args": ["hi"], "enabled": False})
    cfg_on = mcpmod.MCPServerConfig.from_dict("开着的那个", {
        "command": "echo", "args": ["hi"], "enabled": True})

    mgr = mcpmod.MCPManager.__new__(mcpmod.MCPManager)
    mgr._servers = {"关掉的那个": cfg, "开着的那个": cfg_on}
    mgr._loaded = True
    mgr._hosts = {}
    mgr._tools = {}

    listed = {c.name for c in mgr.configured()}
    check("关掉的 server 仍在清单里（能看见才能开回来）",
          listed == {"关掉的那个", "开着的那个"}, f"listed={listed}")

    active = {c.name for c in mgr.active()}
    check("active() 只给开着的", active == {"开着的那个"}, f"active={active}")

    # 关掉的不能真去连 —— 「已关闭」不能只是界面上的说法
    tools, err = await mgr.discover("关掉的那个")
    check("关掉的 server 不给连", not tools and "关闭" in (err or ""),
          f"tools={tools} err={err}")

    ok, msg = await mgr.call("mcp__关掉的那个__x", {})
    check("关掉的 server 不给调", not ok and "关闭" in msg, f"ok={ok} msg={msg}")


async def case_progress_is_visible() -> None:
    """执行过程必须真的推出去 —— 用户看不到就不敢让它跑。

    这条锁的是三个**静默**失效。三个都不报错，
    症状却完全一样：思考块是空的，命令列表也是空的：

    1. `ChatResult` 以前**没有** `reasoning` 字段，
       `getattr(res, "reasoning", "")` 永远返回空串 ——
       思考内容在数据源这一层就没了。
    2. `LocalWS` 包装类只有 `send_json`，没有 `send_text`；
       而发送处的 `except: pass` 把 AttributeError 吃了 ——
       一条 progress 都发不出去，日志一个字都没有。
    3. `_clients` 的键是 **uid**，不是 session_key。
       传错键 → `get()` 返回空元组 → 也是一条不发，同样不报错。
    """
    section("24. 执行过程看得见（思考 + 命令）")
    from wda.ai.client import ChatResult
    from wda.toolkit import build_toolbox, run_tool_loop

    class _Fake:
        """假模型。

        >> 签名必须跟着真 client 走 <<
        原来是 ``chat(self, messages, temperature, tools)``，而真实现
        ``AIClient.chat`` 还有 ``on_reasoning``，``run_tool_loop`` 也一直在传。
        假模型不接这个参数 → TypeError → 整个「过程看得见」用例直接崩。
        这正是项目里那条「签名漏参数」的镜像版本：**实现加了参数，
        测试的替身没跟上，于是测的不是产品而是替身的形状。**

        而且这里不只补参数：**还把它记下来并在第一轮真的调一次**，
        因为「传了 on_reasoning」和「on_reasoning 真被用上」是两件事 ——
        只补签名不验证调用，等于把一条断言换成一句签名声明。
        """

        def __init__(self) -> None:
            self.n = 0
            self.saw_on_reasoning = False
            self.reasoning_pushes: list[str] = []

        async def chat(self, messages, *, temperature=0.7, tools=None,
                       on_reasoning=None, **_ignored):
            self.n += 1
            if on_reasoning is not None:
                self.saw_on_reasoning = True
                # 模拟流式边想边推：推的是累计全文
                for piece in ("先调 ", "system_info ", "拿真实数据。"):
                    await on_reasoning(piece + "")
                    self.reasoning_pushes.append(piece)
            if self.n == 1:
                return ChatResult(
                    text="我看下。",
                    reasoning="先调 system_info 拿真实数据，别瞎猜。",
                    tool_calls=[{"id": "c1", "name": "system_info", "args": {}}],
                )
            return ChatResult(text="还行。", reasoning="数据够了。", tool_calls=[])

    evs: list[dict] = []

    async def _prog(ev):
        evs.append(ev)

    box = await build_toolbox()
    fake = _Fake()          # 存成变量：后面要查「on_reasoning 真进来过没有」
    out, used = await run_tool_loop(
        fake, [{"role": "user", "content": "电脑状态"}], box=box, on_progress=_prog)

    kinds = [e["kind"] for e in evs]
    # >> 锁顺序，不锁条数 <<
    # 原断言是 `kinds[:3] == ["thinking", "tool_start", "tool_end"]`，
    # 它把「正好三条、且顺序固定」当成了契约。而流式思考是**边想边推**的，
    # 一次调用就会产生多条 thinking —— 于是假模型一旦真的模拟流式，
    # 这条断言就红，而产品行为完全正确。
    # 真正的契约只有三条：思考先出现、工具开始先于结束、三类都在。
    first_think = kinds.index("thinking") if "thinking" in kinds else -1
    first_start = kinds.index("tool_start") if "tool_start" in kinds else -1
    first_end = kinds.index("tool_end") if "tool_end" in kinds else -1
    check("三类事件都发了且顺序对",
          first_think >= 0 and first_start > first_think and first_end > first_start,
          f"kinds={kinds}")
    check("思考确实是边想边推（多条）",
          kinds.count("thinking") > 1,
          f"只推了 {kinds.count('thinking')} 条，流式应该分片推")

    think = [e for e in evs if e["kind"] == "thinking"]
    check("思考内容不是空串",
          think and all(e["text"] for e in think),
          f"共 {len(think)} 条，最长 {max((len(e['text']) for e in think), default=0)} 字")

    start = next(e for e in evs if e["kind"] == "tool_start")
    check("工具名翻成了人话", start["label"] == "看电脑状态", f"label={start['label']}")

    end = next(e for e in evs if e["kind"] == "tool_end")
    check("执行结果带上了摘要", bool(end["summary"]) and end["ok"] is True,
          f"ok={end['ok']} summary={end['summary']}")
    check("工具确实跑通了", used == ["system_info"] and "还行" in out,
          f"used={used} out={out[:20]}")
    # >> 补参数不等于用上了 <<
    # 只让假模型接受 on_reasoning、不验证它真被调用，等于把一条断言降级成
    # 一句签名声明。这里要求：传进来了、并且真被推过内容。
    check("on_reasoning 真的传进了模型",
          getattr(fake, "saw_on_reasoning", False) is True,
          "run_tool_loop 没把 on_reasoning 传给 ai.chat，流式思考会静默丢失")
    check("on_reasoning 真被推过内容",
          bool(getattr(fake, "reasoning_pushes", [])),
          "回调传了但一次没调，等于没接")
    check("开始和结束用同一个 id 能配对", start["id"] == end["id"],
          f"{start['id']} vs {end['id']}")

    # --- 送达：WS 包装类没有 send_text
    from wda.adapters.local_ws import LocalWSAdapter

    class _WS:
        def __init__(self):
            self.sent: list[dict] = []

        async def send_json(self, payload):
            self.sent.append(payload)

    a = LocalWSAdapter.__new__(LocalWSAdapter)
    sock = _WS()
    a._clients = {"me": {sock}}
    a._session_clients = {}
    await a.send_progress("local:me", {"kind": "thinking", "text": "想一下"})
    check("session_key 也能送到（键是 uid）", len(sock.sent) == 1, f"sent={len(sock.sent)}")
    if sock.sent:
        check("发出去的是 progress 类型",
              sock.sent[0].get("type") == "progress", str(sock.sent[0].get("type")))
        check("思考内容原样带过去", sock.sent[0].get("text") == "想一下")


async def case_coding_progress_visible() -> None:
    """**coding 通道**也必须看得见思考过程 —— 用户原话：
    「我看不到它的核心思考过程。」

    这条锁的是一个特别容易复发的洞：普通对话走 `run_tool_loop`，
    那条路上有 on_progress；coding 走自己的 `engine.run()`，
    **以前完全没有进度链路**，只有 operation 记录
    （「看清项目：xxx（281 个文件）」这种）。

    两者看起来都像「过程」，但用户要的是前者 ——
    模型自己想什么、正在调哪个工具、改了哪个文件。

    断言写成对**具体实现的假设**，故意写得挑剔：
    只报`_run_flow` 里那一次 chat 是不够的，
    规划 / 修复 / 评审也调模型，漏一处就是「有时候有有时候没有」。
    """
    section("25. coding 通道也看得见思考过程")
    import tempfile
    from pathlib import Path

    from wda.ai.client import ChatResult
    from wda.coding import CodingEngine

    class _FakeAI:
        """每次调用都带 reasoning，且会真的调工具 —— 两头都要验。"""

        def __init__(self) -> None:
            self.calls = 0

        async def chat(self, messages, **kw):
            self.calls += 1
            return ChatResult(
                text="", reasoning=f"第{self.calls}轮我在想",
                tool_calls=[{"id": "t1", "name": "list", "args": {"path": "."}}],
            )

        async def chat_json(self, messages, **kw):
            self.calls += 1
            return {"tool": "list", "args": {"path": "."}}

    async def _exec(command: str, cwd: str):
        return 0, ""

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "a.txt").write_text("hello\n", encoding="utf-8")
        evs: list[dict] = []

        async def _prog(ev):
            evs.append(ev)

        eng = CodingEngine(root, ai=_FakeAI(), executor=_exec,
                           effort="fast", on_progress=_prog)

        check("引擎真的接上了进度回调", eng.on_progress is _prog)
        check("模型客户端被套了层（思考自动转发）",
              type(eng.ai).__name__ == "_ProgressAI",
              f"实际={type(eng.ai).__name__}")

        # 只跑到第一轮工具调用就停 —— 全流程太慢，测的也是同一段代码。
        gen = eng._run_flow("看看这个项目", [])
        try:
            await asyncio.wait_for(gen.__anext__(), timeout=60)
        except (StopAsyncIteration, asyncio.TimeoutError, Exception):  # noqa: B014
            pass
        await eng.release()

    kinds = [e["kind"] for e in evs]
    check("思考事件真的发出来了",
          "thinking" in kinds and all(e.get("text") for e in evs if e["kind"] == "thinking"),
          f"kinds={kinds[:6]}")
    check("工具开始事件发出来了", "tool_start" in kinds, f"共 {len(evs)} 条")

    start = next((e for e in evs if e["kind"] == "tool_start"), None)
    end = next((e for e in evs if e["kind"] == "tool_end"), None)
    check("工具名是人话不是 list.path", start is not None and start["label"] == "列目录",
          f"label={start and start.get('label')}")
    check("开始与结束用同一个 id（前端靠它配对）",
          start is not None and end is not None and start["id"] == end["id"],
          f"{start and start.get('id')} vs {end and end.get('id')}")
    check("结束事件带成败和耗时",
          end is not None and isinstance(end.get("ok"), bool) and end.get("ms", 0) >= 0,
          f"ok={end and end.get('ok')} ms={end and end.get('ms')}")

    # 反证：没给on_progress 时必须**完全不影响**任务（不是崩，也不是多发）。
    with tempfile.TemporaryDirectory() as td2:
        eng2 = CodingEngine(Path(td2), ai=_FakeAI(), executor=_exec, effort="fast")
        check("没接进度回调时不做任何包装", eng2.ai.__class__.__name__ != "_ProgressAI",
              f"实际={eng2.ai.__class__.__name__}")


# ================================================================== 主流程


async def main() -> int:
    print("代码引擎自测（用假模型，不需要 API Key）")
    print("-" * 66)

    case_tool_parse()
    await case_routing()
    await case_workspace_tools()
    await case_ignore_noise()
    await case_path_escape()
    await case_fix_bug()
    await case_verify_failure_repair()
    await case_verify_catches_failure()
    await case_edit_mismatch()
    await case_ambiguous_edit()
    await case_config_detect()
    await case_reviewer_catches_lies()
    await case_done_without_edit()
    await case_async_budget()
    await case_apply_patch()
    await case_raw_integrity()
    await case_verify_truth()
    await case_review_truth()
    await case_security_handler()
    case_multilang_verify()
    case_lint_detect()
    case_verify_truth_no_fake_pass()
    await case_mcp_switch_is_two_way()
    await case_progress_is_visible()
    await case_coding_progress_visible()

    print("\n" + "-" * 66)
    print(f"结果：{PASS}/{PASS + FAIL} 通过")
    if FAIL:
        print("\n失败项：")
        for n, ok, d in RESULTS:
            if not ok:
                print(f"  FAIL  {n}   {d}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
