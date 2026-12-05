"""工具箱自测 —— 验证「模型能真的调工具」，不只是「工具存在」

## 为什么单独写这个

`脚本/MCP验收.py` 测的是 **链路**：server 能连上、工具能列出来、
浏览器真能开网页。它全绿。

但 2026-10-13 查出的真因是：普通对话里模型**一个工具都看不到**。
链路再通，模型用不上，等于没有。

>> 这是最贵的一种 bug：底层全绿，上层没接线。
>> 验收脚本测「能不能」，没测「模型用不用得上」。

所以本测试盯两件事：
  1. 工具规格能不能被模型解析（格式对不对）
  2. 拿到 tool_calls 后，循环能不能把它跑通并回灌（接线对不对）

跑法： .venv/Scripts/python.exe 脚本/工具箱自测.py
不需要 API Key —— 用假模型。
"""

import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda import toolkit as T  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail and not ok else ""))


# ============================================================ 1 工具规格格式
print("---- 工具规格 ----")
specs = T.local_schemas()
check("本地工具规格不为空", len(specs) > 0)
check("数量与声明一致", len(specs) == len(T._LOCAL_SPECS), f"{len(specs)} vs {len(T._LOCAL_SPECS)}")
check("子任务默认工具集不含写文件和桌面动作",
      not T.SUBTASK_READ_ONLY_TOOLS & {"write_file", "make_dir", "move_path", "delete_path",
                                       "screenshot", "click_at", "type_text", "open_app"},
      str(sorted(T.SUBTASK_READ_ONLY_TOOLS)))

for s in specs:
    fn = s.get("function", {})
    n = fn.get("name", "?")
    # OpenAI 兼容格式：缺一个字段整批都会被端点拒掉，且报错很难懂
    check(f"{n} 格式合法",
          s.get("type") == "function"
          and isinstance(fn.get("name"), str) and fn["name"]
          and isinstance(fn.get("description"), str) and fn["description"]
          and isinstance(fn.get("parameters"), dict)
          and fn["parameters"].get("type") == "object",
          f"实际 {s}")

# 描述必须真的告诉模型怎么用 —— 空描述等于没给
for s in specs:
    d = s["function"]["description"]
    check(f"{s['function']['name']} 描述够长（>20字，能教会模型）", len(d) > 20, f"只有 {len(d)} 字")

# 必填参数不能瞎标：标了模型就必须传，不标它可能不传
shot = next((s for s in specs if s["function"]["name"] == "screenshot"), None)
if shot:
    check("screenshot 不强必填 region", "region" not in shot["function"]["parameters"].get("required", []))

# ============================================================ 2 本地工具真能跑
print("\n---- 本地工具真执行 ----")


async def _run_local_tests():
    ok, out = await T._exec_local("system_info", {})
    check("system_info 能跑并返回文本", ok and len(out) > 10, f"ok={ok} out={out[:80]}")

    ok, out = await T._exec_local("list_dir", {"path": str(ROOT)})
    # >> 这里踩过一次测试自身的坑 <<
    # 第一版断言 `"toolkit.py" in out`。结果工具是对的、测试是红的 ——
    # 因为 list_dir 默认只列前 5 项，toolkit.py 排在后面根本没显示。
    # 教训：断言一个**默认就截断**的输出，必须先确认截断规则，
    # 否则测的是「运气」，不是功能。
    check("list_dir 能列出真实目录（看得到条目和计数）",
          ok and "目录" in out and "项" in out, f"ok={ok} {out[:120]}")
    ok_all, out_all = await T._exec_local("list_dir", {"path": str(ROOT), "limit": 500})
    # >> 第二次踩同一个坑 <<
    # 第一版想断言 toolkit.py 在列表里，但它在 wda/ 子目录，**不在顶层**。
    # 工具对不对？完全对。错的是我拿「我以为的目录结构」当标准。
    # 教训：断言要选**确定在那一层**的东西（顶层文件），别选深层文件。
    check("调大 limit 后能看到顶层具体文件名",
          ok_all and "启动.py" in out_all, f"{out_all[:200]}")

    # limit 夹取：模型传 0 或天文数字都不能出事
    ok0, out0 = await T._exec_local("list_dir", {"path": str(ROOT), "limit": 0})
    check("limit=0 不会返回空目录（会被夹到下限）", ok0 and "启动.py" in out0,
          f"{out0[:120]}")
    okhuge, outhuge = await T._exec_local("list_dir", {"path": str(ROOT), "limit": 999999})
    check("limit 超大不会出事（会被夹到上限）", okhuge and len(outhuge) > 0,
          f"{outhuge[:120]}")
    # 非数字不能让整个调用崩
    okbad, outbad = await T._exec_local("list_dir", {"path": str(ROOT), "limit": "很多"})
    check("limit 传非数字不崩（回落默认）", okbad and len(outbad) > 0, f"{outbad[:120]}")

    ok, out = await T._exec_local("read_text_file",
                                  {"path": str(ROOT / "wda" / "toolkit.py"), "lines": 5})
    check("read_text_file 能读到自己", ok and len(out) > 0, f"ok={ok}")
    ok, out = await T._exec_local("read_text_file",
                                  {"path": str(ROOT / "wda" / "toolkit.py"), "lines": "61-121"})
    check("read_text_file 行数范围字符串不崩溃", ok and len(out) > 0, f"ok={ok} {out[:100]}")

    with tempfile.TemporaryDirectory(prefix="wda-csv-") as tmp:
        csv_path = Path(tmp) / "sample.csv"
        csv_path.write_text("month,product,quantity,revenue\n1,a,2,20\n1,b,-1,-10\n2,a,3,30\n", encoding="utf-8")
        ok, out = await T._exec_local("data.csv_summary", {"path": str(csv_path), "group_by": "month"})
        summary = json.loads(out) if ok else {}
        check("CSV 只读汇总返回行数与数值统计",
              ok and summary.get("rows") == 3 and summary.get("numeric", {}).get("revenue", {}).get("sum") == 40,
              f"ok={ok} out={out[:160]}")
        check("CSV 分组求和与负数行识别",
              summary.get("groups", {}).get("1", {}).get("revenue") == 10
              and len(summary.get("negative_rows", [])) == 1, str(summary)[:200])
        ok, out = await T._exec_local("data.csv_summary", {"path": str(csv_path), "group_by": "missing"})
        check("CSV 非法分组列明确失败", not ok and "group_by" in out, out[:120])

    # 不存在的工具名要**明确失败**，不能静默返回空
    ok, out = await T._exec_local("查无此工具", {})
    check("未知工具明确报失败", (not ok) and "没有名为" in out, f"ok={ok} {out[:80]}")

    # 错误参数不能崩，要变成失败文本
    ok, out = await T._exec_local("read_text_file", {"path": "D:/绝对不存在的文件.txt"})
    check("读不存在的文件不崩", isinstance(out, str) and len(out) > 0, f"ok={ok} {out[:80]}")


asyncio.run(_run_local_tests())

# ============================================================ 3 工具循环接线
print("\n---- 工具循环接线（假模型）----")


class FakeResult:
    def __init__(self, text="", tool_calls=None):
        self.text = text
        self.tool_calls = tool_calls or []


class FakeAI:
    """按剧本回放的假模型。

    剧本：第1轮要求调工具 → 第2轮给最终答复。
    用来验证「模型调了工具之后，结果有没有被正确回灌」。
    """

    def __init__(self):
        self.calls = []
        self.saw_tool_result = False

    async def chat(self, messages, temperature=None, tools=None, **kw):
        self.calls.append({"n": len(messages), "tools": len(tools or [])})
        if len(self.calls) == 1:
            return FakeResult(
                text="我看看屏幕上是什么。",
                tool_calls=[{"id": "c1", "name": "system_info",
                             "args": {}}],
            )
        # 第二轮：确认它看到了工具结果
        last = messages[-1]
        if last.get("role") == "tool":
            self.saw_tool_result = "tool" in str(last.get("content", "")).lower() \
                or bool(last.get("content"))
        return FakeResult(text="你电脑运行正常。")


class NoToolAI:
    async def chat(self, messages, temperature=None, tools=None, **kw):
        return FakeResult(text="直接回答，不调工具。")


async def _write_receipt_tests():
    import hashlib
    from unittest.mock import patch
    from wda.modes.system import desktop_ops
    from wda.security import BlockedError

    class WriteAI:
        def __init__(self, args):
            self.args = args
            self.reply = ""
        async def chat(self, messages, **_):
            if messages[-1].get("role") == "tool":
                self.reply = messages[-1]["content"]
                return FakeResult(text="结束")
            return FakeResult(tool_calls=[{"id": "write-test", "name": "write_file", "args": self.args}])

    with tempfile.TemporaryDirectory(prefix="wda-receipt-") as tmp:
        path = Path(tmp) / "brief.json"
        def authorized(raw):
            target = Path(raw).resolve()
            if target != path.resolve():
                raise BlockedError("测试只允许指定产物")
            return target
        with patch.object(desktop_ops, "get_gate") as get_gate:
            gate = get_gate.return_value
            gate.screen_write_path.side_effect = authorized
            gate.screen_read_path.side_effect = authorized
            box = T.ToolBox(local=T.local_schemas())
            payload = '{"city":"深圳","ordered":400}'
            args = {"path": str(path), "content": payload}
            receipts = []
            ai = WriteAI(args)
            await T.run_tool_loop(ai, [{"role": "user", "content": "新建交付文件"}], box=box, receipts=receipts)
            raw = payload.encode("utf-8")
            receipt = receipts[0] if receipts else {}
            check("实际写入回执以磁盘字节为准", receipt.get("verified") is True
                  and receipt.get("bytes") == len(raw) and receipt.get("sha256") == hashlib.sha256(raw).hexdigest()
                  and json.loads(receipt.get("json_preview") or "{}") == json.loads(payload)
                  and f"{len(raw)} 字节" in ai.reply and path.read_bytes() == raw)
            retry = []
            await T.run_tool_loop(WriteAI({**args, "content": "{}"}), [{"role": "user", "content": "尝试覆盖"}],
                                  box=box, receipts=retry)
            check("文件覆盖仍被拒且不登记回执", not retry and path.read_bytes() == raw)
            check("回读不相等时不附内容预览", "json_preview" not in T._written_artifact(str(path), append=False, content="{}"))
            check("追加不回传已有内容", "json_preview" not in T._written_artifact(str(path), append=True, content=""))
            gate.screen_read_path.side_effect = BlockedError("拒绝读")
            check("读取闸门拒绝时不产生回执", not T._written_artifact(str(path), append=False, content=payload))


asyncio.run(_write_receipt_tests())


async def _loop_tests():
    box = T.ToolBox(local=T.local_schemas())
    ai = FakeAI()
    text, used = await T.run_tool_loop(ai, [{"role": "user", "content": "电脑卡吗"}],
                                      box=box)
    check("工具被调用了", used == ["system_info"], f"used={used}")
    check("拿到了最终文字答复", "正常" in text, f"text={text!r}")
    check("工具结果被回灌给模型", ai.saw_tool_result)
    check("模型收到了工具规格", ai.calls and ai.calls[0]["tools"] == len(T.local_schemas()),
          f"{ai.calls}")

    # 不调工具的模型：必须只跑一轮，别硬套第二轮
    ai2 = NoToolAI()
    text2, used2 = await T.run_tool_loop(ai2, [{"role": "user", "content": "你好"}],
                                         box=box)
    check("模型不调工具时正常返回", text2 == "直接回答，不调工具。" and not used2,
          f"{text2!r} {used2}")

    # 空工具箱：退化成纯对话，不能抛异常
    text3, used3 = await T.run_tool_loop(NoToolAI(), [{"role": "user", "content": "hi"}],
                                         box=T.ToolBox())
    check("空工具箱退化为纯对话", text3 == "直接回答，不调工具。" and not used3)

    # 相同工具和参数重复调用：只执行一次，连续重复后强制进入总结。
    class LoopingAI:
        def __init__(self):
            self.n = 0

        async def chat(self, messages, temperature=None, tools=None, **kw):
            self.n += 1
            if tools is None:
                return FakeResult(text="已根据已有结果完成总结。", tool_calls=[])
            return FakeResult(text="还在调…",
                              tool_calls=[{"id": f"c{self.n}", "name": "system_info",
                                           "args": {}}])

    lp = LoopingAI()
    text4, used4 = await T.run_tool_loop(lp, [{"role": "user", "content": "循环"}],
                                         box=box)
    check("重复调用被提前拦截并进入禁工具总结", lp.n == 4, f"跑了 {lp.n} 轮")
    check("重复调用截断后仍有交代", "总结" in text4, repr(text4))

    class MarkupAI:
        def __init__(self): self.n = 0
        async def chat(self, messages, temperature=None, tools=None, **kw):
            self.n += 1
            if self.n == 1:
                return FakeResult(text='<invoke name="system_info"></invoke>', tool_calls=[])
            return FakeResult(text="已根据已有结果完成文字总结。", tool_calls=[])

    markup_ai = MarkupAI()
    markup_text, _ = await T.run_tool_loop(markup_ai, [{"role": "user", "content": "总结"}], box=box)
    check("未执行XML工具调用不会冒充最终答案", markup_ai.n == 2 and "文字总结" in markup_text,
          f"{markup_ai.n} {markup_text!r}")

    class SummaryMarkupAI(LoopingAI):
        async def chat(self, messages, temperature=None, tools=None, **kw):
            self.n += 1
            if tools is None:
                text = '<invoke name="system_info"></invoke>' if self.n == 4 else "最终文字总结"
                return FakeResult(text=text, tool_calls=[])
            return FakeResult(text="还在调…",
                              tool_calls=[{"id": f"c{self.n}", "name": "system_info", "args": {}}])

    summary_markup_ai = SummaryMarkupAI()
    summary_markup_text, _ = await T.run_tool_loop(
        summary_markup_ai, [{"role": "user", "content": "循环"}], box=box)
    check("禁工具总结中的XML调用会被重写", summary_markup_ai.n == 5 and summary_markup_text == "最终文字总结",
          f"{summary_markup_ai.n} {summary_markup_text!r}")

    # 参数持续变化的死循环：仍由 MAX_ROUNDS 截断。
    class VaryingLoopingAI(LoopingAI):
        async def chat(self, messages, temperature=None, tools=None, **kw):
            self.n += 1
            if tools is None:
                return FakeResult(text="预算用完，任务未完成。", tool_calls=[])
            return FakeResult(text="还在调…",
                              tool_calls=[{"id": f"c{self.n}", "name": "system_info",
                                           "args": {"top": self.n}}])

    vp = VaryingLoopingAI()
    await T.run_tool_loop(vp, [{"role": "user", "content": "循环"}], box=box)
    check("变化参数死循环仍被 MAX_ROUNDS 截断", vp.n == T.MAX_ROUNDS + 1, f"跑了 {vp.n} 轮")

    class AlwaysLoopingAI(LoopingAI):
        async def chat(self, messages, temperature=None, tools=None, **kw):
            self.n += 1
            return FakeResult(text="还在调…",
                              tool_calls=[{"id": f"c{self.n}", "name": "system_info", "args": {}}])

    try:
        await T.run_tool_loop(AlwaysLoopingAI(), [{"role": "user", "content": "循环"}], box=box)
        budget_failed = False
    except T.ToolBudgetExceeded:
        budget_failed = True
    check("预算耗尽且总结失败时显式报未完成", budget_failed)


asyncio.run(_loop_tests())

# ============================================================ 4 提示词段
print("\n---- 提示词段 ----")
box = T.ToolBox(local=T.local_schemas())
p = T.tools_prompt(box)
check("提示词段非空", bool(p.strip()))
check("讲了怎么用工具", "调工具" in p or "调用" in p)
check("空工具箱时返回空串（不留空气）", T.tools_prompt(T.ToolBox()) == "")

box2 = T.ToolBox(local=T.local_schemas(), note="浏览器：连不上")
check("MCP 异常被写进提示词（模型知情）", "浏览器：连不上" in T.tools_prompt(box2))

# ============================================================ 5 MCP 默认不开
#
# >> 这一节盯的是什么 <<
# 「每次对话都把 MCP 子进程拉起来」投诉的根子在 build_toolbox 硬编码
# want_mcp=True，且三个调用点没有一个传过 False —— 于是 mcp.auto_load
# 和 probe_on_start 两个开关只管得住启动和代码模式，管不住聊天。
# 这类缺陷不会报错，只会让每句话慢十几秒（npx 冷启动），
# 所以必须用「假 manager 记次数」的方式测，光看代码看不出来。
print("\n---- MCP 默认不开 ----")
import os  # noqa: E402

_real_selftest = os.environ.get("WDA_SELFTEST")


def _want(employee_id="", allowed_mcp=None, want_mcp=None, selftest=None):
    if selftest is None:
        os.environ.pop("WDA_SELFTEST", None)
    elif selftest:
        os.environ["WDA_SELFTEST"] = "1"
    try:
        return T._mcp_wanted(employee_id, allowed_mcp, want_mcp)
    finally:
        os.environ.pop("WDA_SELFTEST", None)
        if _real_selftest is not None:
            os.environ["WDA_SELFTEST"] = _real_selftest


spawn, why = _want(want_mcp=False)
check("显式 want_mcp=False 一定不起进程", spawn is False, f"实际 {spawn} / {why}")
spawn, _ = _want(want_mcp=True)
check("显式 want_mcp=True 一定起（代码模式要用）", spawn is True)
spawn, why = _want(selftest=True)
check("自测环境不为列工具起子进程", spawn is False, why)
spawn, why = _want(allowed_mcp={"mcp__浏览器__browser_navigate"})
check("岗位点名授权了 MCP 就起进程", spawn is True, why)
spawn, why = _want(employee_id="code_engineer", allowed_mcp=set())
check("有岗位但没授权 MCP → 不起（岗位最小权限）", spawn is False, why)


def _want_with_autoload(value: bool, **kw):
    """把 auto_load 钉成指定值再判 —— 这条不能跟着用户改的配置飘。

    否则测试环境里谁把配置打开，这一项就莫名变红，
    而它本来是「默认不开」这条要求的核心断言。
    """
    from wda.config import get_config

    cfg = get_config()
    old = getattr(cfg.mcp, "auto_load", False)
    cfg.mcp.auto_load = value
    try:
        return _want(**kw)
    finally:
        cfg.mcp.auto_load = old


spawn, why = _want_with_autoload(False, employee_id="", allowed_mcp=None)
check("auto_load 关着时，普通对话默认不起进程", spawn is False, why)
spawn, why = _want_with_autoload(True, employee_id="", allowed_mcp=None)
check("auto_load 开着时按老行为起进程（开关仍然说话算数）", spawn is True, why)


class _FakeServer:
    def __init__(self, name):
        self.name = name


class _FakeMgr:
    """记录 discover 被调了几次 —— 起没起进程就看这个。"""

    def __init__(self, with_cache=True):
        self.discovered = 0
        self.catalogued = 0
        self._with_cache = with_cache

    def active(self):
        return [_FakeServer("浏览器"), _FakeServer("文件")]

    def cached(self, name):
        if not self._with_cache:
            return []
        from wda.mcp import MCPTool

        return [MCPTool(server=name, name=f"{name}_do", description="离线清单里的工具",
                        schema={})]

    async def catalog(self, name):
        self.catalogued += 1
        self.discovered += 1
        return self.cached(name), ""


def _toolbox_with_fake(fake, **kwargs):
    """把假 manager 换进 wda.mcp，记录工具发现范围。"""
    from wda import mcp as M

    old = M.get_manager
    M.get_manager = lambda: fake
    try:
        box = asyncio.run(T.build_toolbox(**kwargs))
    finally:
        M.get_manager = old
    return box


for sentence, expected in [
    ('请用 MCP 工具 mcp__acceptance__write_receipt 登记回执', {'acceptance'}),
    ('调用 `mcp__文件__write_file`。', {'文件'}),
    ('用 mcp__docs-v2__read__text 再用 mcp__file__list', {'docs-v2', 'file'}),
    ('MCP 是什么？', set()),
    ('mcp__file__list 是什么？', set()),
    ('不要调用 mcp__file__list。', set()),
    ('不用 MCP 工具 mcp__file__list，直接解释。', set()),
    ('整理会议记录', set()),
    ('notmcp__file__list 或 mcp__file__', set()),
    ('Use `mcp__file__list` to list files.', {'file'}),
    ('Do not use `mcp__file__list`.', set()),
]:
    check(f'明确工具引用：{sentence}', T.requested_mcp_servers(sentence) == expected)

from wda.router import requests_team_dispatch, route_by_rules
from wda.schemas import Mode

for request in (
    '请用板块派活工具排查工单，读取 ticket-rules.json。',
    '请调度数字员工查库存、写报告。',
    '帮我安排两名数字员工，一个核对来源，一个汇总数据。',
    '麻烦协调多位子员工处理这个问题。',
    '请进行团队协作处理这笔订单。',
    '请按板块分工执行，核对订单再生成文件。',
    '请调用 domain.dispatch 处理订单，最后写 brief.json。',
    '请让数字员工团队完成长任务。',
    '请交给相关子智能体处理。',
    '帮我组织数字员工处理工单。',
):
    picked = route_by_rules(request)
    check(f'协作路由：{request}', requests_team_dispatch(request)
          and picked is not None and picked.mode is Mode.CHAT and picked.confidence == 1.0)
for request in (
    '什么是数字员工？', '介绍这个产品里的团队协作。', '不要调用 domain.dispatch。',
    '不要调度数字员工。', '不用使用板块派活工具。', '解释一下 domain.dispatch 的接口。',
    '帮我修复数字员工相关代码。', '列一下有哪些数字员工。', '我不想启动团队协作。',
    '这是一篇介绍团队协作的文档。',
):
    check(f'非协作不触发派单：{request}', not requests_team_dispatch(request))

route = route_by_rules('请用 MCP 工具 mcp__acceptance__write_receipt 写一份回执并统计数量。')
check('明确调用不会被办公关键词抢走', route.mode is Mode.CHAT and route.confidence == 1.0)
route = route_by_rules('请只根据我提供的讨论记录起草执行计划和验收标准，不调用任何工具，也不要执行。\n\n'
                       '推荐方案：调用 mcp__acceptance__write_receipt。')
check('讨论交接送出后只生成文字，不接受方案里的工具指令',
      route.mode is Mode.CHAT and route.supplied_text_only and route.handoff_draft)

with_named = _FakeMgr(with_cache=True)
from wda.config import get_config  # noqa: E402
from unittest.mock import patch  # noqa: E402

# 只在使用假管理器的范围内验证生产分支，不连接真正的 MCP 服务。
with patch.object(get_config().mcp, 'auto_load', False), patch.dict(os.environ):
    os.environ.pop('WDA_SELFTEST', None)
    box_named = _toolbox_with_fake(with_named, requested_servers=frozenset({'文件', '未配置'}))
    check('仅发现点名且已启用的 MCP 服务', with_named.catalogued == 1 and len(box_named.mcp) == 2)
    blocked_named = _FakeMgr(with_cache=True)
    box_blocked = _toolbox_with_fake(blocked_named, want_mcp=False, allowlist={'read_file'},
                                    requested_servers=frozenset({'文件'}))
    check('明确禁用发现和工具白名单不被点名覆盖', blocked_named.catalogued == 0 and not box_blocked.mcp)
    os.environ['WDA_SELFTEST'] = '1'
    isolated_named = _FakeMgr(with_cache=True)
    box_isolated = _toolbox_with_fake(isolated_named, requested_servers=frozenset({'文件'}))
    check('自测模式即使点名也不主动连接 MCP', isolated_named.catalogued == 0 and len(box_isolated.mcp) == 2)


mgr = _FakeMgr(with_cache=True)
box = _toolbox_with_fake(mgr)
check("默认路径一次都不 discover（不拉进程）", mgr.discovered == 0,
      f"实际 discover {mgr.discovered} 次")
check("但模型仍看得见工具清单（来自离线缓存）", len(box.mcp) == 2,
      f"实际 {len(box.mcp)} 个")
check("清单来自缓存这件事写进了 note（用户能问出来）",
      "离线清单" in (box.note or ""), repr(box.note))

mgr_nocache = _FakeMgr(with_cache=False)
os.environ["WDA_SELFTEST"] = "1"
try:
    box2 = _toolbox_with_fake(mgr_nocache)
finally:
    if _real_selftest is None:
        os.environ.pop("WDA_SELFTEST", None)
check("自测里缓存缺失时不现连（否则测试会挂住）",
      mgr_nocache.discovered == 0 and not box2.mcp,
      f"discover {mgr_nocache.discovered} 次 / {len(box2.mcp)} 个工具")

mgr_forced = _FakeMgr(with_cache=False)
# 强制起进程这条路单独验：直接调 build_toolbox(want_mcp=True)
from wda import mcp as M  # noqa: E402

_old_get = M.get_manager
M.get_manager = lambda: mgr_forced
try:
    box3 = asyncio.run(T.build_toolbox(want_mcp=True))
finally:
    M.get_manager = _old_get
check("显式要 MCP 时走 catalog（起一次并落盘）", mgr_forced.discovered == 2,
      f"实际 {mgr_forced.discovered} 次")

# ---- 清单缓存本身：指纹必须跟着配置走 ----
from wda import mcp as M2  # noqa: E402

cfg = M2.MCPServerConfig(name="浏览器", command="npx", args=["@playwright/mcp@latest"])
fp1 = M2._config_fingerprint(cfg)
cfg_changed = M2.MCPServerConfig(name="浏览器", command="npx",
                                 args=["@playwright/mcp@0.0.99"])
check("换 args 之后清单指纹变了（不会拿旧工具喂模型）",
      fp1 != M2._config_fingerprint(cfg_changed), f"{fp1}")
cfg2 = M2.MCPServerConfig(name="浏览器", command="npx", args=["@playwright/mcp@latest"])
check("同配置指纹稳定（否则每次都白起进程）",
      fp1 == M2._config_fingerprint(cfg2))

_tmp = Path(tempfile.mkdtemp(prefix="wda-mcp-manifest-"))
_old_path = M2.MANIFEST_PATH
M2.MANIFEST_PATH = _tmp / "mcp-manifest.json"
try:
    tool = M2.MCPTool(server="文件", name="read_file", description="读文件",
                      schema={"type": "object"})
    check("缓存文件不存在时读到空表（不抛）", M2._read_manifest() == {})
    M2._write_manifest_entry("文件", fp1, [tool])
    back = M2._read_manifest()
    check("写进去的清单读得回来", back.get("文件", {}).get("fingerprint") == fp1,
          str(back)[:120])
    check("工具名与描述都在缓存里",
          back["文件"]["tools"][0]["name"] == "read_file"
          and back["文件"]["tools"][0]["description"] == "读文件")
    m = M2.MCPManager()
    m._loaded = True                      # 别让 cached() 去 load_config 覆盖掉手工塞的
    m._servers["文件"] = cfg2
    got = m.cached("文件")
    check("manager 能从缓存拿到清单且不起进程", [t.qualified_name for t in got] ==
          ["mcp__文件__read_file"], str([t.qualified_name for t in got]))
    m._servers["文件"] = cfg_changed          # 配置变了
    check("配置一变，旧清单立即不认（宁可没有也不给错的）",
          m.cached("文件") == [])
    M2._write_manifest_entry("文件", "坏指纹", [tool])
    m._servers["文件"] = cfg2
    m._tools.clear()
    check("指纹对不上时读不出工具", m.cached("文件") == [])
finally:
    M2.MANIFEST_PATH = _old_path
    shutil.rmtree(_tmp, ignore_errors=True)

# ===========================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)