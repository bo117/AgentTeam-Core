#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""卡死自测：每一处「等待」都得有上限，且到点要说话。

用户原话：**「经常会卡死」**。

## 为什么专门写这个

「卡死」不是一个 bug，是一族：**任何一处没有上限的 await**，
在外面那个东西真不动的时候，都会表现成同一种样子 ——
界面一直转圈、不报错、不结束，日志里也什么都没有。
最要命的是它**看起来像模型慢**，于是所有人都在等，没人去查。

这一族原来有六处，这里逐条钉住：

  1. 流式读：`cfg.timeout`（90s）是 httpx 的**单次读超时**，
     它既不管第一个字节来得多慢，也不管整轮总共能拖多久。
  2. 思考推送：每个 reasoning 增量都往界面推一次**累计全文**，
     界面每收一条整串重渲 —— 长思考能把主线程压成卡顿。
  3. 整轮任务：超过 3s 首响预算回执之后，那条 `await task` 没有上限。
  4. 本地工具：只有 MCP 工具设了超时，`to_thread` 里的桌面动作裸等。
  5. MCP 停进程：`thread.join()` 同步等第三方进程退出，
     等在事件循环里 —— 一个 server 不退，整个界面一起停。
  6. 前端绘制：轨迹页签每条进度整串重画（O(n²) DOM 抖动）。

跑法： .venv\\Scripts\\python.exe 脚本\\卡死自测.py

>> 这些断言为什么不「真连一次模型」 <<
上限类逻辑用真网络测不出来：网络好的时候它永远不触发，
于是测试全绿、用户照卡。这里全部用假流/假 handler 把「不动」
这件事直接造出来，验的是**到点必须中止并且给出能用的原因**。
"""
from __future__ import annotations

import asyncio
import io
import os
import re
import sys
import time
import types
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# 不标记的话 import 链会去拉 MCP 子进程，测「超时」先把自己卡住
os.environ.setdefault("WDA_SELFTEST", "1")

from wda.ai.client import AIError, AIClient, _is_retryable, _paced_lines, ai_error_hint  # noqa: E402
from wda.config import get_config  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}"
          + (f"\n     {detail}" if detail and not ok else ""))


# ===========================================================================
print("---- 1. 流式的两条时间线 ----")


async def _gen(items, *, boom=None, tail_sleep=0.0):
    for it in items:
        yield it
    if tail_sleep:
        await asyncio.sleep(tail_sleep)
    if boom is not None:
        raise boom


def _collect(gen, **kw):
    async def run():
        return [x async for x in _paced_lines(gen, **kw)]
    return asyncio.run(run())


_now = time.perf_counter()

# 1a 正常路径不许丢行、不许多行
_lines = ["data: a", "", "data: b", "data: [DONE]"]
got = _collect(_gen(_lines), started_at=_now, idle=30.0, total=30.0, seen=lambda: 0)
check("加了两条线之后，正常的行一条不少、一条不多", got == _lines, f"实收 {got}")

# 1b 整轮总时限：到点必须抛，而且**不许被当成可重试**
try:
    _collect(_gen(["data: a"], tail_sleep=30.0),
             started_at=_now - 100.0, idle=30.0, total=1.0, seen=lambda: 12)
    check("整轮总时限能掐断", False, "没抛异常 —— 预算用完还在继续等")
except AIError as exc:
    txt = str(exc)
    check("整轮总时限能掐断", True)
    check("掐断时说明跑了多久、上限多少、已经产出多少字",
          "12 字" in txt and "主动掐断" in txt and "整轮上限 1s" in txt, txt)
    # >> 为什么这条必须「不可重试」<<
    # 预算已经花光，再退避重试只是把用户多晾几十秒。
    # `_is_retryable` 是认文案关键字的，所以这里验的是**措辞没漂**。
    check("总时限不进入退避重试（预算没了再试只是拖时间）",
          _is_retryable(exc) is False, f"被判成可重试：{txt}")
except Exception as exc:  # noqa: BLE001
    check("整轮总时限能掐断", False, f"抛的是 {type(exc).__name__}: {exc}")

# 1c 读超时：转成 AIError，并且**该重试**（网络打个小盹值得再试一次）
import httpx  # noqa: E402

try:
    _collect(_gen([], boom=httpx.ReadTimeout("timed out")),
             started_at=_now, idle=30.0, total=30.0, seen=lambda: 0)
    check("httpx 读超时被转成 AIError", False, "没抛 —— 裸的 ReadTimeout 会漏出重试层")
except AIError as exc:
    check("httpx 读超时被转成 AIError（上层才认得住）", True)
    check("读超时会进退避重试", _is_retryable(exc) is True, str(exc))
    check("读超时文案区分「第一个字没来」和「中途停住」",
          "第一个字" in str(exc), str(exc))
except Exception as exc:  # noqa: BLE001
    check("httpx 读超时被转成 AIError", False, f"抛的是 {type(exc).__name__}: {exc}")

# 1d 配置里两条线都存在，且 total > idle（反过来就是自己掐自己）
_ai = get_config().ai
check("配置里有 stream_idle_timeout / stream_total_timeout / hard_turn_timeout",
      all(hasattr(_ai, k) for k in
          ("stream_idle_timeout", "stream_total_timeout", "hard_turn_timeout")))
check("整轮上限 > 空闲上限（否则第一行就会被总时限切掉）",
      _ai.stream_total_timeout > _ai.stream_idle_timeout,
      f"{_ai.stream_total_timeout} vs {_ai.stream_idle_timeout}")
check("硬上限比一波子 Agent（600s）长（中止会连做出来的部分一起丢）",
      _ai.hard_turn_timeout > 600.0, str(_ai.hard_turn_timeout))

_auth_error = AIError("鉴权失败（HTTP 401）：invalid_api_key", retryable=False)
check("401 明确判为不可重试", _is_retryable(_auth_error) is False)
check("401 给到设置页检查 Key 的下一步", "不会自动重试" in ai_error_hint(_auth_error)
      and "API Key" in ai_error_hint(_auth_error), ai_error_hint(_auth_error))
from wda.app import _needs_team_preflight  # noqa: E402
check("数字员工长任务会触发模型预检", _needs_team_preflight("请让数字员工团队完成长任务"))


# ===========================================================================
print("\n---- 2. 思考推送必须节流 ----")


class _FakeResp:
    def __init__(self, lines):
        self.status_code = 200
        self._lines = lines

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln


class _FakeCM:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _FakeClient:
    """只够 _stream_once 用到的那一小块 httpx 接口。"""

    def __init__(self, lines):
        self._lines = lines
        self.timeouts = []

    def stream(self, method, url, json=None, timeout=None):
        self.timeouts.append(timeout)
        return _FakeCM(_FakeResp(self._lines))


def _sse_reasoning(texts):
    out = []
    for t in texts:
        out.append('data: {"choices":[{"delta":{"reasoning_content":"%s"}}]}' % t)
    out.append('data: {"choices":[{"delta":{"content":"好"},'
               '"finish_reason":"stop"}]}')
    out.append("data: [DONE]")
    return out


def _bare_client(lines):
    """造一个不连网的 AIClient：只喂 _stream_once 需要的字段。"""
    c = object.__new__(AIClient)
    fc = _FakeClient(lines)
    c.endpoint = types.SimpleNamespace(model="deepseek-reasoner",
                                       chat_url="http://fake/v1/chat")
    c.cfg = types.SimpleNamespace(stream_idle_timeout=30.0,
                                  stream_total_timeout=900.0,
                                  max_retries=0, timeout=90.0)
    c._stream_ok = True

    async def _http():
        return fc
    c._http = _http
    return c, fc


pushes: list[str] = []


async def _on_reason(full: str) -> None:
    pushes.append(full)


def _run_stream(lines, on_reason):
    """跑一趟真的 _stream_once，返回 (data, 假 client)。"""
    c, fc = _bare_client(lines)

    async def go():
        data, _timing = await c._stream_once(
            fc, "http://fake/v1/chat", {"model": "x", "messages": []},
            on_reason, time.perf_counter(), None)
        return data, fc
    return asyncio.run(go())


segs = [f"想{i}" for i in range(40)]
_full = "".join(segs)
pushes.clear()
_data, _fc = _run_stream(_sse_reasoning(segs), _on_reason)
check("40 条思考增量没有被原样推 40 次（节流生效）",
      len(pushes) <= 4, f"推了 {len(pushes)} 次")
check("最后一次推的是完整累计全文（节流不能丢尾巴）",
      bool(pushes) and pushes[-1] == _full,
      f"最后一条 {pushes[-1:]!r}，全文长度 {len(_full)}")
check("推出去的每一条都是累计前缀（前端只替换、不拼接）",
      all(_full.startswith(p) for p in pushes), str(pushes[:3]))
check("流式请求带上更紧的读超时（而不是沿用 90s）",
      bool(_fc.timeouts) and getattr(_fc.timeouts[0], "read", None) == 30.0,
      str(_fc.timeouts))
# >> 这条才是节流的底线 <<
# 节流只该少推几次，不该少一个字：结果里的 reasoning 必须仍是全文。
# 哪天有人把「不推」改成「不记」，界面看着正常、历史里思考是空的，
# 刷新之后才发现 —— 这正是要避免的那类「当场看不出来」的回归。
check("正文与思考结果没被节流影响（data 里仍是全文）",
      _data["choices"][0]["message"].get("content") == "好"
      and _data.get("_reasoning") == _full,
      f"正文={_data['choices'][0]['message'].get('content')!r} "
      f"思考长度={len(_data.get('_reasoning') or '')}")

# 没有思考内容的流式回答不该推空事件
pushes.clear()
_lines2 = ['data: {"choices":[{"delta":{"content":"答复"},"finish_reason":"stop"}]}',
           "data: [DONE]"]
_d2, _fc2 = _run_stream(_lines2, _on_reason)
check("没有思考内容时不推空事件（前端不用防 undefined）",
      pushes == [] and _d2["choices"][0]["message"].get("content") == "答复",
      str(pushes))


# ===========================================================================
print("\n---- 3. 整轮任务必须有硬上限 ----")

from wda.app import Agent as App  # noqa: E402
from wda.schemas import InboundMessage, Mode  # noqa: E402


class _Bus:
    def __init__(self):
        self.sent = []

    async def send(self, m):
        self.sent.append(m)


def _fake_app(budget: float, hard: float):
    """不启动 Agent，只搭 _run_with_budget 要用到的那几样。"""
    app = object.__new__(App)
    app.cfg = types.SimpleNamespace(ai=types.SimpleNamespace(
        first_reply_budget=budget, hard_turn_timeout=hard))
    app.bus = _Bus()
    app._bg_tasks = set()
    app._task_sessions = {}
    app.gate = types.SimpleNamespace(clear_coding=lambda key: None)
    return app


_MSG = InboundMessage(channel="local", sender="me", text="跑很久")


def _run(budget, hard, handler):
    app = _fake_app(budget, hard)
    t0 = time.perf_counter()
    try:
        return app, asyncio.run(
            app._run_with_budget(_MSG, handler, None, Mode.CHAT)), time.perf_counter() - t0
    except BaseException as exc:  # noqa: BLE001
        return app, exc, time.perf_counter() - t0


_st = {"cancelled": False}


class _StuckHandler:
    async def handle(self, ctx):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            _st["cancelled"] = True
            raise
        return "不该走到这里"


app, exc, dur = _run(0.05, 0.3, _StuckHandler())
check("卡住的任务到点被中止，而不是永远等",
      isinstance(exc, AIError), f"抛的是 {type(exc).__name__}: {exc}")
check("中止时真的 cancel 了后台任务（不是把它晾在那儿继续跑）",
      _st["cancelled"] is True, "任务没收到取消 —— 它会一直占着线程池")
check("中止耗时贴近预算+硬上限（没有拖到 30s）",
      dur < 5.0, f"耗时 {dur:.2f}s")
check("中止文案给了能用的下一步",
      isinstance(exc, AIError) and ("拆小" in str(exc) or "过程记录" in str(exc)),
      str(exc)[:120])

_slow = "干完活"


class _SlowOkHandler:
    async def handle(self, ctx):
        await asyncio.sleep(0.25)
        return _slow


app2, res2, dur2 = _run(0.05, 5.0, _SlowOkHandler())
check("超首响预算先回执（那条 ack 还在）",
      any(getattr(m, "kind", "") == "ack" for m in app2.bus.sent),
      str([getattr(m, 'kind', '') for m in app2.bus.sent]))
check("回执之后正常干完的活，结果原样返回（硬上限不误杀）",
      res2 == _slow, f"拿到 {res2!r}")


class _BoomHandler:
    async def handle(self, ctx):
        raise ValueError("工具箱里缺了一件事")


app3, exc3, _d3 = _run(0.05, 5.0, _BoomHandler())
check("任务自己抛错必须原样冒上去（不能被超时逻辑吞成成功）",
      isinstance(exc3, ValueError), f"抛的是 {type(exc3).__name__}: {exc3}")


# 同一个桌面指示器跟随最近仍在运行的会话，而不是最后一次结束的会话。
async def _overlap():
    app = App()
    first = InboundMessage(channel="local", sender="me", session_id="local:first", text="先运行")
    second = InboundMessage(channel="local", sender="me", session_id="local:second", text="后运行")
    started = {m.id: asyncio.Event() for m in (first, second)}
    release = {m.id: asyncio.Event() for m in (first, second)}

    async def handle(msg):
        started[msg.id].set()
        await release[msg.id].wait()

    app._handle = handle
    a = asyncio.create_task(app._handle_tracked(first))
    await started[first.id].wait()
    b = asyncio.create_task(app._handle_tracked(second))
    await started[second.id].wait()
    last_visible = app.control.get("label") == second.text
    release[second.id].set()
    await b
    restored = app.control.get("active") and app.control.get("label") == first.text
    stopped, _ = app.abort()
    release[first.id].set()
    result, = await asyncio.gather(a, return_exceptions=True)
    return last_visible, bool(restored), stopped and isinstance(result, asyncio.CancelledError), not app.control.get("active")

visible, restored, stopped, idle = asyncio.run(_overlap())
check("并行期间显示最近开始的会话", visible)
check("后开始的会话先完成时，仍显示未完的会话", restored)
check("并行会话结束后，停止按钮仍能停下剩余会话", stopped)
check("所有会话结束后才显示空闲", idle)


# ===========================================================================
print("\n---- 4. 本地工具也要有超时 ----")

from wda import toolkit as T  # noqa: E402

T.TOOL_TIMEOUT = 0.2


class _HangLocal:
    """假桌面动作：模拟一个不响的系统调用（弹窗没人点那种）。"""

    def __call__(self, name, args):
        time.sleep(3.0)
        return True, "其实早就回来了，只是没人等"


_real_run_local = T._run_local
T._run_local = _HangLocal()
_t0 = time.perf_counter()
async def _timed_local():
    started = time.perf_counter()
    result = await T._exec_local("screenshot", {}, context={})
    return result, time.perf_counter() - started
try:
    (ok_local, txt_local), _d = asyncio.run(_timed_local())
finally:
    T._run_local = _real_run_local
check("本地工具卡住时返回失败而不是把整轮钉死",
      ok_local is False and "没返回" in str(txt_local), f"{ok_local} / {txt_local!r}")
check("本地工具超时耗时等于上限（不是那个 3s 的假挂起）",
      _d < 1.5, f"耗时 {_d:.2f}s")

_t0 = time.perf_counter()


class _FastLocal:
    def __call__(self, name, args):
        return True, "正常返回"


T._run_local = _FastLocal()
try:
    ok_fast, txt_fast = asyncio.run(T._exec_local("screenshot", {}, context={}))
finally:
    T._run_local = _real_run_local
check("加了超时之后，正常快的工具不受影响",
      ok_fast is True and txt_fast == "正常返回"
      and (time.perf_counter() - _t0) < 1.0, f"{ok_fast} / {txt_fast!r}")


# ===========================================================================
print("\n---- 5. 停 MCP 进程不许占着事件循环 ----")
# 这一条是「卡死」的头号真因：第三方 server 不退时，join 等在事件循环里，
# 整个界面（包括WebSocket）一起停。改法是 join 带上限 + 挪进线程。
_mcp_src = (ROOT / "wda" / "mcp.py").read_text(encoding="utf-8")
_bare_joins = [ln.strip() for ln in _mcp_src.splitlines()
               if re.search(r"\.join\(\s*\)", ln)]
check("停 server 的 join 都带了 timeout（裸 join 会等在事件循环里）",
      not _bare_joins, f"不带 timeout 的 join：{_bare_joins[:3]}")
check("关闭多个 server 时是并发收的，不是一个一个等满",
      "_drop_async" in _mcp_src and "gather" in _mcp_src)

# 前端：轨迹整串重渲必须做尾沿节流
_web = (ROOT / "wda" / "web" / "index.html").read_text(encoding="utf-8")
check("前端有尾沿节流的绘制入口（避免每个流式碎片整串重画）",
      "function scheduleTraj()" in _web
      and "trajTimer = setTimeout" in _web
      and "if (LAYOUT.rightbar.open) scheduleTraj();" in _web)
# >> 为什么这条要单独钉 <<
# 进度那条合并了是好事；最终回复那次如果也跟着延迟，
# 用户点完「停止」或收到答复后轨迹还停在旧状态 ——
# 「合并渲染」优化最容易顺手改错的就是这种「最后一次必须立刻画」的地方。
check("最终回复那次仍然直接整串重画（不跟着节流一起延后）",
      "if (LAYOUT.rightbar.open) renderTraj();" in _web)


# ===========================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)
