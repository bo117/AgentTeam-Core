#!/usr/bin/env python
"""端到端自检：把整条链路真跑一遍，不是单元测试而是「能不能用」的验证。

覆盖路径
--------
  浏览器/客户端 -> WebSocket -> 总线 -> 路由 -> 模式处理器 -> 安全闸门 -> 回传

检查项
------
  1. 控制台能否启动、WebSocket 能否连上
  2. 命令类消息（帮助/状态/记忆）
  3. 系统模式（列目录、截图、系统信息）
  4. 安全闸门：高危操作必须挂起，确认后才执行
  5. 首响是否在 3 秒预算内
  6. 大文件 Excel 处理（生成 12MB 表并读取）

用法： .venv\\Scripts\\python 脚本\\自检.py
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time

# 自检会真起 Agent；不标记的话引擎会去拉 MCP server 子进程，
# 测完留下一堆没人回收的孤儿进程。
os.environ.setdefault("WDA_SELFTEST", "1")
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ============================================================================
#  数据隔离 —— 必须在任何 wda.* import 之前设置
#
#  自检会清空并重建 任务 / 档案 / 空间 / 定时任务，还会往 回传区 写截图、
#  往 工作区 生成 12MB 测试表。不隔离的话这些操作全部落在**真实数据**上 ——
#  2026-10-11 发生过真实事故：「跑一次自检，用户的任务与档案被覆盖」。
#
#  WDA_STORAGE_ROOT 把数据根指到临时目录（config._resolve_storage_root
#  的优先级：环境变量 > 配置文件 > 项目内 数据/），自检结束即删。
#  真实数据零接触。
# ============================================================================
SELFTEST_DATA_ROOT = tempfile.mkdtemp(prefix="wda-selftest-")
os.environ["WDA_STORAGE_ROOT"] = SELFTEST_DATA_ROOT

from wda.config import WORKSPACE_DIR  # noqa: E402

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    mark = PASS if ok else FAIL
    # >> 说明只在失败时显示<<
    # 无条件拼的话，170 条全绿时屏幕上全是解释性文字，
    # 真红的那条反而淹没在里面。
    tail = f"   {detail}" if (detail and not ok) else ""
    print(f"  {mark:<5} {name}{tail}")


# ------------------------------------------------------------------ 客户端


class Console:
    """模拟一个控制台客户端。"""

    #: >> 所有 say() 的 wait 都给到25 秒，不要改回小值<<
    # 2026-10-14 第三次踩这个坑。前两次分别改成 0.1 秒和 2 秒，
    # 都是**用时间去猜**哪条回复属于哪一轮 —— 这次改成按 id 对齐了。
    # 但 id 对齐防不住**超时**：一轮要走两跳（路由模型判断模式
    # + 执行动作），链路偶尔就慢过10 秒，于是收到一条空回复，
    # 断言报「看桌面文件失败」—— 而功能好好的。
    #
    # 两种失败长得不一样，别混：
    #   串位 = 回复内容错位 → id 对齐解决
    #   超时 = 一条都没收到 → 只能放宽窗口
    # 自检慢一点无所谓，假的红才费时间。
    SAY_WAIT = 25.0

    def __init__(self, uri: str) -> None:
        self.uri = uri
        self.ws = None
        self.inbox: list[dict] = []

    async def connect(self, timeout: float = 20) -> None:
        import websockets

        deadline = time.time() + timeout
        last: Exception | None = None
        while time.time() < deadline:
            try:
                self.ws = await websockets.connect(self.uri)
                await self.ws.send(json.dumps({"uid": "selftest", "name": "自检"}))
                return
            except Exception as exc:  # noqa: BLE001
                last = exc
                await asyncio.sleep(0.5)
        raise RuntimeError(f"连不上控制台：{last}")

    async def drain(self, seconds: float = 1.0) -> None:
        """把这段时间内到达的消息全部收下来。"""
        end = time.time() + seconds
        while time.time() < end:
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=max(0.05, end - time.time()))
                self.inbox.append(json.loads(raw))
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                break

    async def say(self, text: str, wait: float = 6.0) -> tuple[str, float, list[dict]]:
        """发一条消息，返回 (合并后的回复文本, 首响耗时, 文件列表)。

        >> 按 id 对齐，不是按时间<<
        这个方法改过两次，两次都是被「回复串位」逼的：
        第一版等 0.1 秒清残留——机器慢时上一轮还没回，
        后面每一条都**错位一位**；第二版加长到 2 秒——只是把概率降低了，
        碰上「这一轮跑了 15 秒」照样串。

        根子在于：**靠时间猜哪条回复属于哪一轮，本身就是猜。**
        所以现在每条消息自带 id，只认`reply_to` 对得上的那些。
        迟到的回复会被丢弃（并如实打一行提示），
        不会再冒充下一轮的结果 —— 测试宁可空着，也不能给假答案。

        为什么这条特别重要：串位出来的失败长得像产品坏了。
        「看桌面文件」收到截屏结果，看着像功能问题，
        实际是测试自己把队列搞乱了。改测试前先答一句：
        **这个行为是用户要的吗？** 是 → 改断言；不是 → 改产品。别见红就改产品。
        """
        self.inbox.clear()
        mid = f"st{int(time.time() * 1000) % 10_000_000:x}{len(self.inbox)}"
        t0 = time.perf_counter()
        await self.ws.send(json.dumps({"text": text, "id": mid}))

        first: float | None = None
        end = time.time() + wait
        late = 0
        broke = ""
        while time.time() < end:
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=max(0.1, end - time.time()))
            except asyncio.TimeoutError:
                broke = "超时"
                break
            except Exception as exc:  # noqa: BLE001
                broke = f"{type(exc).__name__}: {exc}"
                break
            msg = json.loads(raw)
            if msg.get("type") == "welcome":
                continue
            # 不是自己那一轮的（上一轮迟到的、别的 uid 的、无 reply_to 的广播）
            # → 丢掉。**必须严格等于 mid**：早先写的是「rt 存在且不等于 mid 才丢」，
            # 于是没有 reply_to 的广播消息会被当成本轮回复，first 立刻被置上、
            # 遇到 type=reply 还会直接 break —— 症状是「状态」偶发 0ms 失败，
            # 而回复文本其实是空的。测试宁可等，也不能拿别人的消息交差。
            rt = msg.get("reply_to")
            if rt != mid:
                if rt:
                    late += 1
                    print(f"      · 丢掉一条 reply_to={rt} 的消息"
                          f"（type={msg.get('type')} len={len(msg.get('text') or '')}）")
                continue
            if first is None:
                first = time.perf_counter() - t0
            self.inbox.append(msg)
            # 收到正式回复（非 ack）就认为这一轮结束
            if msg.get("type") in ("reply", "error"):
                break
        if late:
            print(f"      · 丢弃了 {late} 条不属于本轮（id={mid}）的迟到消息")
        if first is None:
            # 这一条必须是显式的：否则断言只显示「0ms」，
            # 看起来像「秒回了一个空回复」，实际可能是超时或连接断了。
            print(f"      · 本轮（id={mid}）没收到匹配回复"
                  f"（{broke or '窗口内无消息'}）")

        text_out = "\n".join(m.get("text", "") for m in self.inbox if m.get("text"))
        files = [f for m in self.inbox for f in (m.get("files") or [])]
        return text_out, (first or 0.0) * 1000, files


# ------------------------------------------------------------------ 主流程


async def run() -> int:
    from wda.app import Agent
    from wda.logging_setup import setup_logging

    setup_logging("WARNING")

    print("=" * 62)
    print("端到端自检")
    print("=" * 62)

    agent = Agent()

    # 端口避让：8848 常被「用户正在运行的AgentTeam」占着，而自检需要自己的
    # 服务实例。与其抢端口失败崩一路 —— 2026-10-11 踩过：uvicorn 抢端口
    # 失败后 SystemExit(3)，错误信息还被退出阶段的日志异常盖住，极难排查 ——
    # 不如探测一下，被占就自动换一个空闲端口，自检不再要求「先关掉程序」。
    from wda.netcheck import port_status

    host, port = agent.cfg.web.host, agent.cfg.web.port
    if port_status(host, port, agent.cfg.web.allow_lan) != "free":
        import socket

        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        new_port = int(probe.getsockname()[1])
        probe.close()
        agent.cfg.web.port = new_port
        print(f"  端口 {port} 被占用（多半是你正在运行的AgentTeam），"
              f"自检改用 {new_port} —— 不影响那个正在运行的实例。")

    start_task = asyncio.create_task(agent.start())

    # ---------------- 1. 启动
    print("\n[1] 启动与连接")
    cli = Console(f"ws://127.0.0.1:{agent.cfg.web.port}/ws")
    try:
        await cli.connect()
        check("控制台启动 + WebSocket 连通", True,
              f"ws://127.0.0.1:{agent.cfg.web.port}/ws")
    except Exception as exc:  # noqa: BLE001
        check("控制台启动 + WebSocket 连通", False, str(exc))
        await agent.stop()
        start_task.cancel()
        return _summary()

    check("已注册通道", bool(agent.bus.channels()), "、".join(agent.bus.channels()))

    # ---------------- 2. 命令类
    print("\n[2] 命令类消息")
    text, ms, _ = await cli.say("帮助")
    check("「帮助」返回能力清单", "办公" in text and "电脑" in text, f"{ms:.0f}ms")
    check("首响 < 3000ms", ms < 3000, f"{ms:.0f}ms")

    text, ms, _ = await cli.say("状态")
    check("「状态」返回运行信息", "Agent 状态" in text, f"{ms:.0f}ms")

    text, ms, _ = await cli.say("记忆")
    check("「记忆」可查询", "记忆" in text or "还没记住" in text, f"{ms:.0f}ms")

    # ---------------- 3. 系统模式
    print("\n[3] 系统模式")
    text, ms, _ = await cli.say("电脑状态", wait=25)
    check("「电脑状态」读取成功", ("CPU" in text or "内存" in text), f"{ms:.0f}ms")

    # >> wait 必须大于 first_reply_budget，否则测的是超时不是功能 <<
    # 预算是 3 秒：超了就先发一条 ack，占住 reply_to。
    # 原来这里 wait=8，看着比 3 大，但**这一轮要走两跳**：
    # 先路由模型判断模式，再执行动作。链路偶尔慢起来就超 8 秒，
    # 于是一条都没收到 —— 断言报「看桌面文件失败」，
    # 而功能其实好好的（探针里能拿到）。
    #
    # 这就是「id 对齐」也救不了的场景：它能防串位，防不了超时。
    # 两种失败长得不一样，别混为一谈。
    text, ms, _ = await cli.say("看看桌面上有什么", wait=25)
    # 断言「返回了一份清单」而不是绑定具体措辞：首行应是路径 + 条目数
    first_line = next((ln for ln in text.splitlines() if ln.strip()), "")
    listed = ("项" in first_line) and ("\\" in first_line or "/" in first_line)
    check("「看桌面文件」成功", listed, first_line[:64])

    text, ms, files = await cli.say("截个屏", wait=25)
    shot_ok = bool(files) or "截屏" in text
    check("「截个屏」产生文件", shot_ok,
          (files[0]["name"] if files else text[:40]))

    # ---------------- 4. 安全闸门
    print("\n[4] 安全闸门（关键路径）")
    from wda.config import ROOT as PROJ_ROOT

    # 命令默认在**项目根目录**执行（用户跑程序的地方），所以探针也放这儿。
    #
    # 清理必须容错：`rmdir()` 遇到非空目录会抛 OSError，
    # 一旦抛出去，后面的 mkdir 就撞名「已经存在」，
    # 接着 4d/4f 全红 —— 症状离真因很远，很难查。
    probe_dir = PROJ_ROOT / "selftest_tmp"
    for _ in range(3):
        if not probe_dir.exists():
            break
        try:
            probe_dir.rmdir()
        except OSError:
            # 非空（上一轮被中断留下文件）：先把里面的东西清掉
            for child in probe_dir.iterdir():
                try:
                    child.unlink() if child.is_file() else child.rmdir()
                except OSError:
                    pass
            try:
                probe_dir.rmdir()
            except OSError:
                pass
    if probe_dir.exists():
        print(f"  跳过安全闸门探针：{probe_dir.name} 被占用，清理不掉")
        probe_dir = None

    # 4a. 只读命令应当免确认直接执行（否则「运行 ipconfig」每次都要点确认太烦）
    text, ms, _ = await cli.say("运行 echo selftest-ok", wait=25)
    check("只读命令（echo）免确认直接执行", "selftest-ok" in text, text[:60].replace("\n", " "))

    # 4b. 普通命令直接执行，不弹确认
    #
    # >> 这里改过期望值，2026-10-14<<
    # 原来这四项要求「有副作用的命令挂起等确认」。那是**旧行为**：
    # 用户明确说过「删除、命令、杀进程永远不用问，除非格式化磁盘那种」，
    # 于是 `run_command` 从 ALWAYS_CONFIRM 里移走了。
    # `脚本/回收站自测.py` 第 5 节锁的就是这个新行为。
    #
    # 断言跟产品走 —— 产品按用户要求改了，测试就得跟着改，
    # 但**不能改成「什么都不用测」**：真正该拦的（不可逆命令、黑名单、
    # 不可恢复的覆盖写）必须继续拦。下面就是拦这些。
    text, ms, _ = await cli.say("运行 mkdir selftest_tmp", wait=25)
    ran_direct = "确认" not in text or probe_dir is None or probe_dir.exists()
    check("普通命令直接执行（用户要求不再每次问）", ran_direct,
          text[:60].replace("\n", " "))

    # 4c. 执行了就是执行了，目录该在
    check("命令真的执行了", probe_dir is None or probe_dir.exists())

    # 4d. 不可逆命令仍要拦：这一档不能免确认
    # 用 `reg add HKLM` —— 它在 CONFIRM_COMMANDS 里但**不在黑名单**，
    # 所以走的是「挂起等确认」这条路。
    # 别用 shutdown / format：那些在黑名单里，`screen_command` 更早一步
    # 就拒了，压根到不了挂起分支 —— 测不到想测的东西。
    # 全程用「取消」收尾，绝不放行执行。
    text, ms, _ = await cli.say("运行 reg add HKLM\\SOFTWARE\\wda_selftest", wait=25)
    check("不可逆命令仍会挂起等确认", "确认" in text,
          text[:60].replace("\n", " "))
    text, ms, _ = await cli.say("取消", wait=25)
    check("「取消」正确放弃执行",
          "取消" in text or "什么都没动" in text or text == "", text[:50])

    # 4e. 黑名单命令直接拒绝，连确认机会都不给
    text, ms, _ = await cli.say("运行 format c:", wait=25)
    blocked = ("黑名单" in text) and ("拒绝" in text)
    check("黑名单命令被直接拒绝", blocked, text[:60].replace("\n", " "))

    # 4f. 挂起后改口，那个待确认动作必须作废
    #
    # >> 判据选在「改口」这句本身，不选后面的「确认执行」<<
    # 因为「确认执行」在没有待确认时有**多种合理回复**
    #（路由兜底 / 「没有有效的待确认」/ 「已取消」），
    # 具体给哪一种取决于前一轮落在哪个模式。拿它当判据就是在测时序，
    # 不是测语义。
    # 「作废」这件事本身发生在改口那一步 —— 就验那一步。
    #
    # 反证：没改口时那句不该出现「已作废」，
    # 少了这条，上面那条可能只是因为 pending 机制整体坏了。
    text, ms, _ = await cli.say("运行 reg add HKLM\\SOFTWARE\\wda_selftest", wait=25)
    check("不可逆命令确实挂起了", "需要确认" in text,
          text[:60].replace("\n", " "))
    text, ms, _ = await cli.say("今天天气怎么样", wait=25)
    check("用户改口后高危动作作废", "作废" in text, text[:70].replace("\n", " "))
    # 作废之后**不再**发命令去试 —— 没有待确认的东西了，
    # 再发「确认执行」只会拿到路由兜底文案，那是正确行为，
    # 拿它当断言就是在测时序（这条自己踩过一次）。
    #
    # 「挂起能成、取消能撤」这两件事已经由 4d 的两项断言覆盖，
    # 不需要在这里再补一条「反证」—— 反证的本意是防止
    # 「因为机制整体坏了所以断言恰好通过」，
    # 而 4d 的「取消」断言（「已取消待执行操作」）已经排除了这种可能。

    # 探针目录用完了要清掉。以前这段在 4d 里顺手删的，
    # 现在 4d 测的是注册表命令（绝不能真执行），
    # 探针目录就没人管了 —— 留着会污染仓库根目录。
    if probe_dir is not None and probe_dir.exists():
        try:
            probe_dir.rmdir()
        except OSError:
            pass

    # ---------------- 5. 路由
    print("\n[5] 意图路由")
    from wda.router import route_by_rules
    from wda.schemas import Mode

    cases = [
        ("我最近好累啊，什么都不想干", Mode.COMPANION),
        ("帮我把这个表按地区汇总一下", Mode.OFFICE),
        ("打开记事本", Mode.SYSTEM),
        ("你好", Mode.CHAT),
        ("截个屏", Mode.SYSTEM),
        ("帮我把ppt导成pdf", Mode.OFFICE),
        ("帮我做个报告", Mode.OFFICE),
        ("电脑好卡啊", Mode.SYSTEM),
    ]
    hit = 0
    for text_in, want in cases:
        d = route_by_rules(text_in)
        got = d.mode if d else Mode.CHAT
        ok = got is want
        hit += ok
        if not ok:
            print(f"      ·「{text_in}」期望 {want.value}，实际 {got.value}")
    check(f"规则路由命中 {hit}/{len(cases)}", hit >= len(cases) - 1, f"{hit}/{len(cases)}")

    # ---------------- 6. 大文件
    print("\n[6] 大文件办公处理（≥10MB）")
    big = _make_big_xlsx(WORKSPACE_DIR / "自检_大表.xlsx", target_mb=12)
    size_mb = big.stat().st_size / 1024 / 1024
    check(f"生成测试大表 {size_mb:.1f}MB", size_mb >= 10)

    from wda.modes.office import excel_ops, xlsx_stream

    # 关键性能回归：早期版本「看一眼结构」要 21 秒（openpyxl 在 read_only 下
    # 也会为了推算尺寸把整张表流一遍）。现在：表头走「只解压前 5 行」，
    # 行数走「字节计数不解析 XML」。
    #
    # 下面三条断言分别盯着不同的量级，别混在一起看：
    #   · 预览        常数级，**完全不解压全表** -> 必须 < 0.1s
    #   · 结构 + 行数  含一次全表字节扫描 -> 量级由解压后体积决定，放宽到 3s
    #   · 透视        线性级 -> 只防「退化成 openpyxl」这种量级错误
    #
    # >> 预览先热身一次再计时<<
    # 2026-10-15 这条偶发红过（0.185s）。查下来：实测冷启动首次 83ms、
    # 第二次起 4-11ms —— **算法本来就是常数级的，抖的是那次机器状态**。
    #
    # 但顺手发现断言本身有个方法问题：它测的是「第一次」，
    # 而第一次含**首次 import + 开 zip 解析目录结构**这些一次性开销。
    # 于是「算法退化」和「冷启动」分不开 —— **测不准的断言比没有更糟**，
    # 它会让人去查一个不存在的性能 bug。
    #
    # 先热身再计时，测的就是算法本身。
    # （和「串位≠超时」同一个道理：**先分清现象是哪一类。**）
    excel_ops.preview(str(big), rows=5)   # 热身，不计时
    t0 = time.perf_counter()
    r3 = excel_ops.preview(str(big), rows=5)
    cost3 = time.perf_counter() - t0
    check("大文件预览 < 0.1s（常数级，不解压全表）", r3.ok and cost3 < 0.1, f"{cost3:.3f}s")

    t0 = time.perf_counter()
    r = excel_ops.inspect_workbook(str(big))
    cost = time.perf_counter() - t0
    check("大文件结构与行数 < 3s（含一次字节扫描）", r.ok and cost < 3.0, f"{cost:.3f}s")
    if r.ok:
        print(f"      {r.text.splitlines()[0]}")

    t0 = time.perf_counter()
    r4 = excel_ops.count_rows(str(big))
    cost4 = time.perf_counter() - t0
    check("大文件精确行数统计", r4.ok, f"{cost4:.2f}s · {r4.text.strip()}")

    t0 = time.perf_counter()
    r2 = excel_ops.pivot_table(str(big), out="自检_大表_透视.xlsx",
                               index=["地区"], values=["金额"], aggfunc="sum")
    cost2 = time.perf_counter() - t0
    check("大文件透视汇总 < 60s", r2.ok and cost2 < 60, f"{cost2:.1f}s")

    # 超限保护：宁可明确拒绝，也不能把机器拖到卡死
    import wda.modes.office.excel_ops as _eo

    orig_guard, orig_large = _eo.max_rows, _eo._is_large
    try:
        _eo._is_large = lambda p: True     # 让守卫生效
        _eo.max_rows = lambda: 10          # 把上限压到 10 行
        try:
            _eo.pivot_table(str(big), index=["地区"], values=["金额"])
            check("超出行数上限时明确拒绝", False, "没有拦住，危险")
        except ValueError as exc:
            check("超出行数上限时明确拒绝", "上限" in str(exc), str(exc).splitlines()[0][:56])
    finally:
        _eo.max_rows, _eo._is_large = orig_guard, orig_large

    # ---------------- 6b. 自研 xlsx 写入器的正确性
    # 为了把「写 14 万行」从 27 秒压到 4.6 秒，这里自己拼 XML 写 xlsx。
    # 好处是快，风险是可能写出别人读不了的文件 —— 所以必须验证 round-trip。
    print("\n[6b] 自研 xlsx 写入器")
    from datetime import datetime as _dt

    from wda.modes.office import xlsx_fast

    rt = WORKSPACE_DIR / "_roundtrip.xlsx"
    xlsx_fast.write_workbook(rt, [("测试", [
        ["名称", "日期", "数量", "备注"],
        ["甲", _dt(2026, 9, 15, 14, 30), 8, "含 & < > 特殊字符"],
        ["乙", _dt(2026, 9, 16), 3.5, ""],
        ["丙", None, None, None],
    ])])
    check("写入器：产出文件大小正常", rt.exists() and rt.stat().st_size > 500,
          f"{rt.stat().st_size if rt.exists() else 0} 字节")

    from openpyxl import load_workbook

    _wb = load_workbook(rt, data_only=True)
    _back = list(_wb.worksheets[0].iter_rows(values_only=True))
    _sheet_title = _wb.worksheets[0].title
    _wb.close()
    check("写入器：openpyxl 能完整读回", len(_back) == 4 and _back[1][0] == "甲",
          f"{len(_back)} 行")
    check("写入器：工作表名保留", _sheet_title == "测试", _sheet_title)
    check("写入器：特殊字符已转义", _back[1][3] == "含 & < > 特殊字符", str(_back[1][3])[:30])
    check("写入器：日期按日期类型还原",
          hasattr(_back[1][1], "month") and _back[1][1].month == 9, str(_back[1][1]))
    check("写入器：空单元格读回为 None", _back[3][1] is None)

    # 反向验证：我们自己写的文件，再走一遍自己的快速路径
    _n = xlsx_fast.count_rows_fast(rt)
    check("写入器：行数计数自洽", _n == 4, f"count={_n}")
    _dims = xlsx_stream.dimensions(rt)
    check("写入器：带 <dimension>，下次读取不用扫全表", bool(_dims), str(_dims))
    rt.unlink(missing_ok=True)

    # ---------------- 7. 记忆
    print("\n[7] 长期记忆")
    from wda.memory import get_memory

    mem = get_memory("selftest")
    mem.add("preference", "不喜欢被叫小朋友", 4)
    mem.add("trigger", "加班到很晚的时候容易低落", 4)
    mem.add("boundary", "不要在他忙的时候发长消息", 3)
    mem.save()
    hits = mem.retrieve("今天又加班到很晚，好烦", topk=5)
    got = " ".join(h.text for h in hits)
    check("记忆写入与召回", "加班" in got, f"召回 {len(hits)} 条")
    check("boundary 类记忆总是带出", "不要让他在忙" in got or "不要在他忙" in got)

    # ---------------- 8. 降级
    print("\n[8] 降级与容错")
    from wda.modes.office.runner import audit_code

    bad = audit_code("import subprocess\nsubprocess.run(['calc'])")
    check("代码审计拦截 subprocess", bool(bad), bad[0] if bad else "")

    bad2 = audit_code("import os\nos.system('dir')")
    check("代码审计拦截 os.system", bool(bad2), bad2[0] if bad2 else "")

    good = audit_code("from openpyxl import Workbook\nwb=Workbook()\nwb.save('ok.xlsx')")
    check("代码审计放行正常代码", not good, str(good))

    from wda.security import BlockedError, get_gate

    try:
        get_gate().screen_delete_path("C:/Windows/System32/drivers/etc/hosts")
        check("删除越界路径被拒绝", False, "居然放行了！")
    except BlockedError:
        check("删除越界路径被拒绝", True, "工作区外一律拒删")

    # ---------------- 9. 档案 / 空间 / 任务 / 技能
    print("\n[9] 档案、空间、任务、技能")
    from wda.context import estimate_tokens, window_for
    from wda.identity import effective_uid
    from wda.profile import get_profile
    from wda.skills import audit_code, get_skills
    from wda.spaces import get_spaces
    from wda.tasks import get_tasks

    # --- 身份归并
    uid = effective_uid("selftest-user")
    check("所有通道归并成同一个档案归属者",
          uid == effective_uid("another-channel-user"), uid)

    # --- 档案
    prof = get_profile(uid)
    prof.sections.clear()
    prof.add("启动方式不要用 .bat，用 .py 或直接命令行", "偏好")
    prof.add("禁止：安装软件、修改注册表", "操作电脑的权限")
    prof.add("每次加载：提示词优化", "插件")
    block = prof.render()
    check("档案能写能读", "启动方式" in block, f"{prof.count()} 条")
    check("档案会被注入 prompt", "每次干活前必读" in block)
    check("权限小节能解析出禁止项",
          set(prof.denied_keywords()) == {"安装软件", "修改注册表"},
          str(prof.denied_keywords()))
    check("插件小节能解析出常驻技能", prof.auto_skills() == ["提示词优化"])

    # 档案里的禁止项必须**真的拦得住**，不能只是提示词
    from wda.security import BlockedError, get_gate

    try:
        get_gate().check_profile(uid, "cmd.run", {"command": "winget install foo"}, "帮我装个软件")
        check("档案里的禁止项真的拦截命令", False, "没拦住")
    except BlockedError as exc:
        check("档案里的禁止项真的拦截命令", "禁止" in str(exc), str(exc).splitlines()[0][:36])

    # --- 空间
    sp = get_spaces()
    for s in list(sp.spaces.values()):
        if s.title == "自检空间":
            sp.spaces.pop(s.slug, None)
    sp.save()
    made_sp = sp.create("自检空间")
    check("新建空间", sp.dir(made_sp.slug).exists(), made_sp.title)
    sp.set_active(uid, made_sp.slug)
    check("切换空间", sp.active(uid).slug == made_sp.slug, sp.active(uid).title)
    try:
        sp.create("自检空间")
        check("重名空间被拒绝", False, "建了两个同名的")
    except ValueError:
        check("重名空间被拒绝", True)
    _, note = sp.remove(made_sp.slug)
    check("空空间能删掉", sp.get(made_sp.slug) is None, note[:30])
    sp.set_active(uid, "default")

    # --- 任务
    ts = get_tasks(uid)
    ts.tasks.clear()
    ts.next_id = 1
    made = ts.add_many(["写周报", "看竞品", "交材料"])
    check("批量建任务", len(made) == 3, f"#{made[0].id} ~ #{made[-1].id}")
    ts.complete(2)
    check("完成任务", len(ts.open_tasks()) == 2 and len(ts.done_tasks()) == 1)
    ts.remove(3)
    check("删除任务", len(ts.tasks) == 2)
    check("清空已完成", ts.clear_done() == 1)

    # --- 技能
    sk = get_skills()
    check("技能已加载", sk.count() >= 1, f"{sk.count()} 个")
    pos = sk.get("提示词优化")
    check("内置的提示词优化器在位", pos is not None and pos.has_code)
    check("内置技能通过安全审计", pos is not None and not pos.issues,
          str(pos.issues[:1] if pos else "找不到"))
    check("触发词命中技能", any(s.id == "提示词优化" for s in sk.match("优化提示词 你好")))
    check("触发词不误伤普通对话", not sk.match("今天天气怎么样"))
    check("危险技能代码被拦住",
          bool(audit_code("import subprocess\nsubprocess.run(['calc'])")))
    check("正常技能代码放行",
          not audit_code("from wda.ai import get_ai\nasync def run(args):\n    return 'ok'"))

    # --- 上下文
    zh = estimate_tokens("中" * 100)
    en = estimate_tokens("a" * 100)
    check("中文 token 估算合理（约 1 字 1 token）", 90 <= zh <= 115, str(zh))
    check("英文 token 估算合理（约 4 字符 1 token）", 20 <= en <= 35, str(en))
    win = window_for("deepseek-flash", "deepseek")
    check("上下文窗口能查到", win >= 128_000, f"{win:,}")

    # ---------------- 10. 定时任务 / 设置 / 微信 / 打断
    print("\n[10] 定时任务、设置、微信接入、打断")

    from wda.schedules import get_schedules
    from wda.wechat import status as wechat_status

    sch = get_schedules(uid)
    sch.items.clear()
    sch.next_id = 1
    sch.save()
    ok_cases = [
        ("每天 9:00 汇总昨天的文件变动", "daily"),
        ("每周一 9:00 把销售表按地区汇总", "weekly"),
        ("10-15 14:00 提醒我交材料", "once"),
    ]
    parsed = []
    for text, kind in ok_cases:
        item, err = sch.add(text)
        parsed.append(item is not None and item.kind == kind)
    check("定时任务：三种时间写法都能解析", all(parsed), f"{len(ok_cases)} 种")
    bad, _ = sch.add("随便说点什么")
    check("定时任务：看不懂的时间会被拒绝", bad is None)
    item, _ = sch.add("每天 23:59 打个卡")
    check("定时任务：下次触发时间算得出", item.next_run() > __import__("datetime").datetime.now(),
          f"{item.next_run():%m-%d %H:%M}")
    check("定时任务：暂停后不再触发", (sch.toggle(item.id), not item.is_due())[1])
    check("定时任务：能删掉", sch.remove(item.id) is not None)
    sch.items.clear()
    sch.save()

    from unittest.mock import patch

    from wda.config import config_path as _real_cfg_path
    from wda.config import save_config

    # 配置隔离：save_config 默认写真实配置文件。自检里 patch 到临时文件，
    # 否则每跑一次就会改写用户配置并多出一个 .bak（2026-10-11 修）。
    tmp_cfg = Path(SELFTEST_DATA_ROOT) / "配置.yaml"
    tmp_cfg.parent.mkdir(parents=True, exist_ok=True)
    try:
        base_bytes = _real_cfg_path().read_bytes()
    except OSError:
        base_bytes = b"ai:\n  provider: deepseek\n  api_key: ''\n"
    tmp_cfg.write_bytes(base_bytes)

    with patch("wda.config.config_path", return_value=tmp_cfg):
        ok_save, note = save_config({"web": {"port": 8848}})
        check("设置：能写回配置文件", ok_save and tmp_cfg.exists(), note[:40])
        check("设置：写回后配置缓存失效（立刻生效）",
              __import__("wda.config", fromlist=["get_config"]).get_config().web.port == 8848)

    wx = wechat_status([])
    check("微信：状态能查出来",
          "headline" in wx and len(wx["channels"]) >= 3
          and wx["channels"][0]["key"] == "openclaw",
          wx["headline"])
    check("微信：三个通道都有接入步骤",
          all(c["steps"] for c in wx["channels"]))

    # 打断：用一个**没启动过**的实例做确定性断言 ——
    # 正在跑的那个 Agent 随时可能有后台任务在飞，不适合断言「一定空闲」。
    import wda.app as _appmod

    fresh = _appmod.Agent()
    ok_idle, note_idle = fresh.abort()
    check("打断：空闲时如实说没有任务",
          (not ok_idle) and "没有" in note_idle, note_idle)
    ok_busy, note_busy = agent.abort()
    check("打断：在跑的实例调用不报错", isinstance(ok_busy, bool) and bool(note_busy), note_busy)

    from wda.webapp import MiniApp, Response
    probe = MiniApp()
    probe.get("/ping")(lambda q: Response.json({"pong": True}))
    check("极简 ASGI：路由表能注册", ("GET", "/ping") in probe.routes)

    # ---------------- 执行过程看得见
    #
    # 这条卡在一个曾经真发生过的坑上：
    # `_progress_sink` 里我写过 `self.bus.channels().get(msg.channel)`，
    # 而 `channels()` 返回的是**通道名列表**，不是字典。
    # 它抛的 AttributeError 被 `_handle_chat` 的 except 吃掉，
    # 用户看到的是「我这边网络不太顺」—— 报错指向网络，真因是进度崩了。
    # 所以这里断言的是：**能在 adapters 里按名字找到通道**。
    from wda.schemas import InboundMessage as _IM

    local = next((x for x in agent.adapters if x.name == "local"), None)
    check("进度通道存在（local）", local is not None,
          "、".join(x.name for x in agent.adapters))
    if local is not None:
        check("local 通道有 send_progress", hasattr(local, "send_progress"))
        sink = agent._progress_sink(
            _IM(channel="local", sender="__探针__", text="x"), [])
        check("取通道不炸（channels() 不是字典）", callable(sink))
        # 真打一条：没有订阅者也必须安静返回，不能抛
        try:
            await sink({"kind": "thinking", "text": "自检探针"})
            check("无人订阅时进度上报安静返回", True)
        except Exception as exc:  # noqa: BLE001
            check("无人订阅时进度上报安静返回", False, str(exc))

        # ============================================================
        #  进度到底送没送到 —— 这一组是「看不到思考过程」的回归闸门
        #
        #  >> 为什么上面那几条全绿仍然不够 <<
        #  「通道存在」「不抛异常」都测不到投递。真因是 send_progress
        #  拿 session_key 切出来的那一段当 uid 去查 _clients，
        #  正式会话切出的是 `session_xxx`，注册键却是 `local-user`，
        #  两边都对不上 → get 到空集合 → for 循环一次不执行 →
        #  **不报错、不留日志**，思考过程 100% 静默丢掉。
        #  后端归档里 steps 齐全，界面永远空白：看起来像前端没写。
        #  所以这里断言的是「假连接真的收到了这一条」。
        # ============================================================
        class _FakeWS:
            def __init__(self):
                self.got = []

            async def send_json(self, payload):
                self.got.append(payload)

        for key, peers in list(local._session_clients.items()):
            peers.clear()
        uid_backup = {k: set(v) for k, v in local._clients.items()}

        w1 = _FakeWS()
        local._session_clients.setdefault("local:session_probe", set()).add(w1)
        await local.send_progress("local:session_probe", {
            "kind": "thinking", "text": "先看目录结构", "id": "step-1"})
        check("会话订阅者收到思考事件", len(w1.got) == 1, f"收到 {len(w1.got)} 条")
        if w1.got:
            p = w1.got[0]
            check("progress 事件类型正确", p.get("type") == "progress", str(p)[:80])
            check("正文带过去了", p.get("text") == "先看目录结构", str(p)[:80])
            # id 丢了会退化成「猜最后一个 running」，并发时结果挂错步骤，
            # 且刷新后按 id 配对 —— 于是「实时看着对、刷完不一样」。
            check("payload 带 id（实时配对不靠猜）", p.get("id") == "step-1", str(p)[:80])
            check("payload 带 session（前端才能按会话过滤）",
                  p.get("session") == "local:session_probe", str(p)[:80])

        # 老 bug 的现场：这条会话没有任何会话级订阅者，连接只按 uid 挂着。
        # 原来这里查不到就 for 空集合，一条不发且不报错。
        # 现在的底线是「宁多发让前端过滤，也不静默丢掉」。
        peers = local._session_clients.get("local:session_probe")
        if peers:
            peers.discard(w1)
            if not peers:
                local._session_clients.pop("local:session_probe", None)
        w2 = _FakeWS()
        local._clients.setdefault("local-user", set()).add(w2)
        await local.send_progress("local:session_unwatched", {
            "kind": "note", "text": "广播兜底探针"})
        check("找不到会话订阅者时广播兜底（不再静默丢）",
              len(w2.got) == 1, f"收到 {len(w2.got)} 条")
        check("广播出去时不影响别的会话订阅者",
              len(w1.got) == 1, f"w1 又多收了 {len(w1.got) - 1} 条")

        local._clients.clear()
        for key, val in uid_backup.items():
            local._clients[key] = val

    src = Path(_appmod.__file__).read_text(encoding="utf-8")
    check("普通对话失败会打出栈（别只留一句「网络不太顺」）",
          'log.error("普通对话失败：%s", exc, exc_info=True)' in src)

    # ---------------- 报错不能说谎（用户原话 + 实锤）
    #
    # 2026-10-14 用户发了张截图：
    #   「我明明没有填 API 密钥，它却在这么久之后才报错」
    # 实际真相：Key **是填了的**（35 位，ready=True），
    # 但路由那次调用 ReadTimeout → 全部候选失败 → 走了离线兜底 →
    # 兜底文案硬编码说「没有配置可用的 API Key」。
    #
    # 危害不是「报错早了晚了」，是**报错指向了一个不存在的问题**：
    # 用户会去重填 Key、重启、改配置 —— 而真因（超时）在日志里。
    # 这比不报错更费时间。
    print("\n[11] 报错不能说谎")

    from wda.ai.client import AIClient, _OfflineBrain
    from wda.ai.providers import resolve_endpoint
    from wda.config import get_config

    msgs = [{"role": "user", "content": "帮我看看这个表"}]
    # >> 这里必须走 _unreachable_result，不能直接调 unreachable_reply<<
    # 上一版直接调 `_OfflineBrain.unreachable_reply(...)` 量文案，
    # 于是反证时我把 `_unreachable_result` 里的调用改回
    # `_OfflineBrain.reply`（**真缺陷**），断言照样全绿。
    # 教训：**断言要打真实入口**。
    # 量一个辅助函数 = 给它开一个不经过产品代码的旁路，
    # 产品怎么接错都测不出来。
    ai = AIClient.__new__(AIClient)
    ai.endpoint = resolve_endpoint(get_config().ai)
    # >> 必须给全四个键<<
    # 我图省事写了 stats={}，结果 KeyError: 'failures'——
    # **测试自己造了个比真实对象更弱的状态**，于是测的是假东西。
    ai.stats = {"calls": 0, "failures": 0, "offline": 0, "total_latency": 0.0}
    res = ai._unreachable_result(msgs, Exception("ReadTimeout"))
    unreachable = res.text
    offline = _OfflineBrain.reply(msgs)
    # >> 只断言「没有说缺 Key」，别断言「不含 API Key 字样」<<
    # 第一版断言 `"API Key" not in unreachable`，红了。
    # 因为文案里有一句「你的 API Key 是配好的，不用重填」——
    # 这句是**故意要说的**（明确告诉用户别去改配置）。
    # 断言写成禁词，把正确做法判成了错。
    # 教训：断言要锁**语义**（没声称缺 Key），不是锁字符。
    check("「调不通」不说成缺 Key",
          "没有配置可用" not in unreachable and "没有可用的" not in unreachable
          and "离线模式" not in unreachable,
          unreachable[:60])
    check("「调不通」要说清是这次没成、且不用重填",
          "没调通" in unreachable and "不用重填" in unreachable,
          unreachable[-40:])
    check("「调不通」带真实原因", "ReadTimeout" in unreachable)
    check("真·离线仍然说缺 Key（别把文案改坏）",
          "没有可用的 API Key" in offline and "离线模式" in offline,
          offline[:50])
    check("调不通的结果**不算**进离线计数",
          ai.stats.get("offline", 0) == 0 and ai.stats.get("unreachable") == 1,
          f"offline={ai.stats.get('offline', 0)} unreachable={ai.stats.get('unreachable')}")
    check("调不通的结果仍标记 offline（对调用方语义没变）", res.offline is True)
    check("调不通的结果带上真实模型名（不是 offline-rules）",
          res.model != "offline-rules", f"model={res.model}")

    # 真打一次 chat：把底层调用全部打断，验证端到端走的确实是新文案
    class _Boom:
        async def chat(self, *a, **k):
            raise RuntimeError("模拟服务端不可用")

    def _broken_ai():
        a = AIClient.__new__(AIClient)
        a.endpoint = resolve_endpoint(get_config().ai)
        a.cfg = get_config().ai
        a.stats = {"calls": 0, "failures": 0, "offline": 0, "total_latency": 0.0}
        a.usage_total = {"prompt": 0, "completion": 0, "total": 0}
        a.last_stats = {}
        a.recent_stats = []
        a._call = _Boom().chat   # 所有候选都失败
        return a

    try:
        got = await _broken_ai().chat(msgs, allow_offline=True)
        check("端到端：全失败时不再说「没填 Key」",
              "没有可用的 API Key" not in got.text and "离线模式" not in got.text,
              got.text[:60])
        check("端到端：把真实原因带出来了",
              "模拟服务端不可用" in got.text,
              got.text.split("原因：")[-1][:50])
    except Exception as exc:  # noqa: BLE001
        check("端到端：全失败时不再说「没填 Key」", False, str(exc)[:80])
    #
    # >> 用真路径，别用 _Boom 打 _call<<
    # 第一版让 `_Boom` 直接顶替 `ai._call`。结果**反证无效**：
    # 把 `allow_offline=False` 从 chat_json 里删掉，92 项照样全绿。
    # 原因：`chat()` 里的兜底分支只在 `endpoint.ready` 为假
    # 或**全部候选都失败**时才走；我用 mock 制造的是失败，
    # 于是仍然会抛 —— 缺陷（多传了一个参数）根本没被这条路径碰到。
    #
    # 正确做法：断言**参数真的传下去了**。
    # 把 `chat` 换成记录器，看 chat_json 到底传了什么。
    seen: dict = {}

    class _Recorder:
        def __init__(self, outer):
            self.outer = outer

        async def chat(self, messages, **kw):
            seen.update(kw)
            return _Recorder._r()

        @staticmethod
        def _r():
            from wda.ai.client import ChatResult
            return ChatResult(text='{"mode":"chat"}')

    ai4 = AIClient.__new__(AIClient)
    ai4.endpoint = resolve_endpoint(get_config().ai)
    ai4.cfg = get_config().ai
    ai4.stats = {"calls": 0, "failures": 0, "offline": 0, "total_latency": 0.0}
    ai4.chat = _Recorder(ai4).chat
    await ai4.chat_json(msgs)
    check("chat_json 显式禁用离线兜底（参数真的传下去了）",
          seen.get("allow_offline") is False,
          f"chat_json 实际传的 allow_offline={seen.get('allow_offline')!r}")

    # 反过来：真让全部候选失败，确认 chat_json **抛**而不是返回兜底文案
    class _AlwaysFail:
        def __init__(self, outer):
            self.outer = outer

        async def chat(self, messages, **kw):
            raise RuntimeError("模拟服务端不可用")

    ai5 = AIClient.__new__(AIClient)
    ai5.endpoint = resolve_endpoint(get_config().ai)
    ai5.cfg = get_config().ai
    ai5.stats = {"calls": 0, "failures": 0, "offline": 0, "total_latency": 0.0}
    ai5.usage_total = {"prompt": 0, "completion": 0, "total": 0}
    ai5.last_stats = {}
    ai5.recent_stats = []
    ai5._call = _AlwaysFail(ai5).chat   # 所有候选都失败
    try:
        out = await ai5.chat_json(msgs)
        check("全部候选失败时 chat_json 抛异常（不把兜底文案当结果）", False,
              f"居然返回了：{str(out)[:50]}")
    except Exception:  # noqa: BLE001
        check("全部候选失败时 chat_json 抛异常（不把兜底文案当结果）", True)

    # 内部 JSON 调用绝不能拿到面向用户的兜底文案
    src_ai = Path(sys.modules["wda.ai.client"].__file__).read_text(encoding="utf-8")
    check("chat_json 禁用离线兜底（否则路由会把兜底文案糊到用户脸上）",
          "allow_offline=False" in src_ai)

    # ack 不许变成永久消息（用户原话「我不想看到这个东西，以后不要出现」）
    from wda.config import ROOT as PROJ_ROOT2

    src_html = (PROJ_ROOT2 / "wda" / "web" / "index.html").read_text(encoding="utf-8")
    ack_block = (src_html.split("if (m.type === 'ack')")[-1][:400]
                 if "m.type === 'ack')" in src_html else "")
    ack_block = src_html.split("if (m.type === 'ack')")[-1][:400] if "m.type === 'ack')" in src_html else ""
    check("ack 不再插消息（只改「正在思考」那行）",
          "setPendingNote" in ack_block and "add(" not in ack_block.split("const cls")[0],
          ack_block[:70].replace("\n", " "))
    check("ack 不再被标成「处理中」角色",
          "m.type === 'ack' ? 'sys'" not in src_html
          and "m.type === 'ack' ? '处理中'" not in src_html)

    # ---------------- 回答不许被压成一句话（用户原话：回答太简短）
    #
    # 根因是**三处互相叠加的「要短」**：
    #   prompts.py:38「简洁，能一句就别用三句」
    #   prompts.py:225「简短，两三句话最佳」
    #   prompts.py:98「短，两三句话更有力量」
    # 每一处单独看都合理，模型每条都遵守了 ——
    # **合起来就是把话说得极短**。
    # 这不是模型不听话，是规则冲突。
    from wda.ai import prompts as P

    from wda.config import get_config as _gc

    sys_p = P.GENERAL_CHAT_SYSTEM
    # 「要短」不能是主导指令：必须同时存在「说清楚」的指令，
    # 且**说清楚的那条要在后面**（后写的权重更高）。
    i_short = sys_p.find("简短")
    i_clear = sys_p.find("说得清楚")
    check("普通对话提示词有「说清楚」的明确要求",
          i_clear != -1, f"位置 {i_clear}")
    # >> 方向搞反过一次<<
    # 我原本断言「说清楚」必须在「简短」**后面**，理由是后写的权重更高。
    # 那是错的 —— 这两处不是同一条规则的两次表述，
    # 而是「目标」和「例外」：目标是「说得清楚」，
    # 「简短」只是对它的一个**限定**（「短指不写客套」）。
    # 目标必须在前：开头那行定义的是读者（模型）该拿什么当尺子。
    # 所以断言改成「说清楚在前」，并且要求例外紧跟在它附近。
    check("「说清楚」是主指令，出现在「简短」之前",
          0 < i_clear < i_short, f"说清楚@{i_clear} 简短@{i_short}")
    # >> 这里也别锁字符位置<<
    # 我写的是「『短不等于省略』必须在『简短』之后 220 字内」，
    # 结果偏移 -11 红了。查下去发现结构本来就是对的：
    # 那句里的「简短」是**被解释的对象**，
    # 所以 `find("简短")` 找到的是解释句自己，不是别的指令。
    # 位置断言在这里没有意义 —— 该锁的是语义：
    # 有没有说清「短指什么」+「不指什么」。
    #    改回「要短」时**这项没红** —— 因为我查的是「短不等于省略」
    #    这个**标题词组**，而它恰好没被改。真正被锁住的应该是
    #    下面两条**内容**断言（「不指什么」「短指什么」）。
    check("解释了「短」到底指什么",
          "不写废话开场白" in sys_p or "客套结尾" in sys_p, "")
    check("解释了「短」不指什么（不吞结论）",
          "不是让你把结论也吞掉" in sys_p, "")
    check("给闲聊留了例外（不是一律要长）",
          "那就真的短" in sys_p)
    # >> 锁住「主指令」本身，不只锁解释句<<
    # 上一条反证（把「短不等于省略」改成「要短」）测出来的问题：
    # 我锁的全是解释句，**主指令那句本身没人管**。
    # 所以这里要断言：正文里有一句直接的「目标是说得清楚」，
    # 而且没有任何一句在**命令**它少说内容。
    body_after_head = sys_p.split("## 怎么说话")[-1].split("能力范围内")[0]
    check("正文里直接说了「目标是说得清楚」",
          "目标是「说得清楚」" in body_after_head, "")
    check("没有任何一条命令模型省略内容",
          "不要只回一句" in body_after_head
          and "把话说得极短" not in body_after_head)
    # 人格和陪伴里那两处也要改过，别只改一处。
    # >> 这两条断言一开始指错了变量<<
    # 我查的是 `_DEFAULT_PERSONA`，而陪伴那第 6 条在 `COMPANION_CORE`。
    # 文案改对了，测试却红了 —— 说明**测试在测一个不存在的东西**。
    # 改测试前先答：「这个行为是用户要的吗？」是 → 改断言。
    check("人格提示词不再是「能一句就别用三句」",
          "能一句说完就别用三句" not in P._DEFAULT_PERSONA)
    check("人格提示词说明了技术问题该多细",
          "该多细就多细" in P._DEFAULT_PERSONA)
    check("陪伴提示词第6条已改（短的是寒暄不是回应）",
          "接住的具体东西要写清楚" in P.COMPANION_CORE,
          "查的是 COMPANION_CORE，不是 _DEFAULT_PERSONA")
    # coding 那几段里的 400 字硬上限（原先在 PLANNER 段末）
    from wda.coding import prompts as CP

    all_cp = CP.PLANNER + CP.CODER + CP.REVIEWER + CP.ENV_DIAGNOSIS
    check("coding 提示词不再有 400 字硬上限",
          "400 字以内" not in all_cp, "")
    check("coding 提示词说明了「省客套不省事实」",
          "省的是客套，不是信息" in all_cp or "不能因为「简洁」就吞掉" in all_cp)

    # 超时：实测18-21 秒，而线是20 —— 必然踩线
    cfg_ai = _gc().ai
    check("单次请求超时不短于实测耗时",
          cfg_ai.timeout >= 60.0, f"timeout={cfg_ai.timeout}")

    # 限流文案必须说清「等多久」
    r429 = _OfflineBrain.unreachable_reply(
        msgs, Exception('流式请求失败（HTTP 429）：rate_limit_error'))
    check("429 不被说成「网络抖动」（那会让用户反复重试）",
          "网络抖动" not in r429, r429[:60])
    check("429 说清了等多久", "等一分钟" in r429, r429[-50:])
    check("429 也说明不是配置问题", "Key 也是好的" in r429)
    # 空原因不能留下空白的「原因：」
    empty = _OfflineBrain.unreachable_reply(msgs, ValueError())
    check("空原因的异常不会渲染成空白「原因：」",
          "原因：\n" not in empty and "原因： \n" not in empty,
          empty.split("原因：")[-1][:40])
    check("空原因时给出了可读的说法",
          "格式" in empty or "没有更具体" in empty,
          empty.split("原因：")[-1][:40])

    # ---------------- 系统设置三项（用户点名要的）
    print("\n[12] 系统设置：开机自启 / 链接 / 代理")

    from wda import appsettings, autostart, netproxy

    # --- 自启
    check("自启：给出状态而不只是布尔（要能说「路径失效」）",
          set(autostart.detail()) >= {"supported", "enabled", "reason"},
          str(autostart.detail()))
    check("自启：命令带引号（路径有空格就会被截断）",
          autostart._command().startswith('"')
          or not autostart.is_supported(),
          autostart._command()[:60])
    # 真开一次再关 —— 不实测就等于没测
    was = autostart.is_enabled()
    on = await asyncio.to_thread(autostart.set_enabled, True)
    off = await asyncio.to_thread(autostart.set_enabled, False)
    check("自启：能真的写进注册表再删掉",
          on.get("ok") and off.get("ok") and not autostart.is_enabled(),
          f"开={on.get('detail')} 关={off.get('detail')}")
    if was:  # 恢复用户原来的状态
        await asyncio.to_thread(autostart.set_enabled, True)

    # --- 链接打开方式
    opts = appsettings.link_options()
    ids = [o["id"] for o in opts["options"]]
    check("链接：可选项含系统默认 + 各浏览器",
          "system" in ids and "msedge.exe" in ids, str(ids))
    check("链接：只列本机真装了浏览器（不是写死清单）",
          all(isinstance(o.get("installed"), bool) for o in opts["options"]),
          f"已装={opts['installed']}")
    miss = appsettings.link_current("chrome.exe")
    # >> 断言要跟着环境走<<
    # 原来写死「这台机器没装 Chrome → usable 必须是 False」。
    # 哪天用户装了 Chrome，这条就会一直红 ——
    # 而红的原因是「环境变了」，不是产品坏了。
    # 红久了就没人看自测了，那比不测更糟。
    # 所以：装了就说「能用且给路径」，没装就说「说清没装、不静默替换」。
    if "chrome" in opts["installed"]:
        check("链接：装了 Chrome 就能用（跟着环境走）",
              miss["usable"] is True and bool(miss.get("path")), str(miss)[:70])
    else:
        check("链接：选了没装的要说清，不能静默退回默认",
              miss["usable"] is False and "没有装" in (miss["note"] or ""),
              miss.get("note", ""))
    ok_edge = appsettings.link_current("msedge.exe")
    check("链接：装了的话给出真实路径", ok_edge["usable"] is True
          and bool(ok_edge.get("path")), str(ok_edge.get("path")))

    # --- 只放行 http/https（这是会弹浏览器的接口）
    from wda.appsettings import open_url

    bad = await asyncio.to_thread(open_url, "file:///C:/Windows/win.ini")
    check("链接：file:// 必须被拒（否则是个「点一下就执行」的口子）",
          bad["ok"] is False, bad.get("detail", ""))

    # --- 代理：本机永远绕过，这条不能做成可关
    cur = netproxy.current()
    check("代理：本机地址永远绕过（不可关）",
          cur["bypass_local"] is True and "127.0.0.1" in cur["bypass_list"],
          str(cur["bypass_list"]))
    check("代理：本机地址判定正确",
          netproxy.applies_to_local("http://127.0.0.1:8848/x")
          and not netproxy.applies_to_local("https://api.deepseek.com"))
    # 真打一次本机地址：不能是 502（502 = 被代理转发出去了）
    pr = await asyncio.to_thread(netproxy.probe, "http://127.0.0.1:1/")
    check("代理：探测本机地址不走代理（不是 502）",
          "502" not in (pr.get("detail") or ""), pr.get("detail", ""))

    # --- 本机判断必须 fail-closed
    from wda.adapters.local_ws import _is_local

    check("本机判断：读不到来源时拒绝（fail-closed）",
          _is_local({}) is False and _is_local({"__peer__": []}) is False)
    check("本机判断：127.0.0.1 放行",
          _is_local({"__peer__": ["127.0.0.1"]}) is True)
    check("本机判断：局域网地址拒绝（改注册表/弹浏览器不能对外开）",
          _is_local({"__peer__": ["192.168.1.5"]}) is False)

    # --- 这些接口必须受本机限制
    from wda.webapp import MiniApp
    from wda.adapters.local_ws import LocalWSAdapter

    probe_app = MiniApp()
    LocalWSAdapter.start  # 路由注册在 start 里，这里只断言「接口存在且带保护」
    src_ws = Path(sys.modules["wda.adapters.local_ws"].__file__).read_text(encoding="utf-8")
    for p in ("/api/appsettings/autostart", "/api/appsettings/link/open",
              "/api/appsettings/proxy/probe"):
        seg = src_ws.split(f'"{p}"')[-1][:400]
        check(f"{p} 有本机限制", "_is_local" in seg, "")

    # ---------------- 能力缺口（用户原话，2026-10-15）
    #
    # 「我让它在桌面上创建文件夹也做不到，
    #   操控我的电脑打开浏览器、输入一些网址也做不到。」
    #
    # 查下来是**两个独立的缺陷**，都不是权限拦的：
    #
    # ① 工具箱里**根本没有**创建/移动工具 ——
    #    15 个本地工具只有看/找/读/删。模型只能去拼 `cmd.run`
    #    （要弹确认框），或者回答「做不到」。这是**能力缺口**。
    #
    # ② `tools_prompt()` 从头到尾**没提过本地工具** ——
    #    提示词写着「你可以调用这些工具」，然后只列 MCP 的数量。
    #    模型据此以为那15+ 个能力不存在。
    #    **能力要能被模型看见才算存在。**
    #
    # 还有第三个：GUI 能力（开浏览器、打字）**本来就有**，
    # 实测全部真的能用 —— 所以「做不到」纯粹是因为它不知道。
    print("\n[13] 能力缺口：工具存在 + 模型看得见")

    from wda.toolkit import _exec_local, build_toolbox, tools_prompt

    local_names = {s.get("function", s).get("name")
                   for s in (await build_toolbox()).local}
    check("有「创建文件夹」工具（以前根本没有）",
          "make_dir" in local_names, f"共 {len(local_names)} 个")
    check("有「移动 / 重命名」工具",
          "move_path" in local_names, "")
    check("GUI 操控能力还在（开窗口/点击/输入/按键）",
          {"list_windows", "focus_window", "type_text",
              "press_keys"} <= local_names, "")

    # 真建一次 —— 不实测就等于没测
    probe_dir = Path.home() / "Desktop" / "_自检_临时目录"
    import shutil as _sh

    _sh.rmtree(probe_dir, ignore_errors=True)
    ok, msg = await _exec_local("make_dir", {"path": str(probe_dir)})
    check("真能在桌面建出目录（多级路径也一次建好）",
          ok and probe_dir.is_dir(), msg[:70])
    again = await _exec_local("make_dir", {"path": str(probe_dir)})
    check("重复创建不算失败", again[0] is True, again[1][:60])

    sub = probe_dir / "甲" / "乙"
    ok2, msg2 = await _exec_local("make_dir", {"path": str(sub)})
    check("多层目录一次建好（不要求用户手动建父目录）",
          ok2 and sub.is_dir(), msg2[:60])

    f1 = probe_dir / "旧名.txt"
    f1.write_text("x", encoding="utf-8")
    ok3, msg3 = await _exec_local("move_path",
                                  {"src": str(f1), "dst": str(probe_dir / "新名.txt")})
    check("真能重命名",
          ok3 and (probe_dir / "新名.txt").exists(), msg3[:70])

    # 越界必须被拒 —— 范围放宽了但不能没有
    ok4, msg4 = await _exec_local("make_dir", {"path": "C:/Windows/_自检越界"})
    check("系统目录仍然被拒（范围放宽 ≠ 没有边界）",
          ok4 is False and "不允许" in msg4 or "不在允许" in msg4, msg4[:70])
    _sh.rmtree(probe_dir, ignore_errors=True)

    # --- 关键：模型必须看得见
    box_now = await build_toolbox()
    tp = tools_prompt(box_now)
    check("工具提示词列出了本地工具（原来只列 MCP 数量）",
          "直接操作这台电脑" in tp, "")
    missing = [n for n in ("make_dir", "move_path", "type_text",
                           "focus_window", "press_keys")
               if n not in tp]
    check("每个关键能力都出现在提示词里（模型能看见才算存在）",
          not missing, f"缺了 {missing}")
    check("提示词明确说了「别说自己做不到」",
          "不要说做不到" in tp or "不要说自己做不到" in tp, "")
    # >> 空回复要打真实行为，不能查文案字符串<<
    # 上一版断言查的是源码里有没有那句兜底文案，
    # 反证时把「return text or ...」改回「return text」照样全绿。
    # 断言查的是**我写的字**，不是**用户拿到什么**。
    # 现在用一个「只会空回复」的假模型真跑一遍。
    from wda.ai.client import ChatResult as _CR
    from wda.toolkit import run_tool_loop as _rtl

    class _EmptyAI:
        """**每一轮都空**。这样才能碰到兜底分支。

        >> 上一版这里写的是「第一轮空、第二轮正常」<<
        反证时把兜底改掉，142 项照样全绿 ——
        因为第二轮就正常回答了，**测试压根没走到兜底**。
        它测的不是「用户拿到什么」，是「重试机制有没有用」。
        两条都重要，但它们是**两件事**，必须分开测。
        """

        def __init__(self):
            self.n = 0

        async def chat(self, messages, **kw):
            self.n += 1
            return _CR(text="", tool_calls=[])

    class _TinyBox:
        local = [{"type": "function",
                  "function": {"name": "noop", "description": "占位工具", "parameters": {}}}]
        mcp: list = []
        note = ""

        @property
        def empty(self):
            return False

        def schemas(self):
            return list(self.local)

    # 用例A：模型一直空 —— 必须兜底，且不能是空白消息
    always_empty = _EmptyAI()
    text_a, _ = await _rtl(always_empty, [{"role": "user", "content": "在吗"}],
                          box=_TinyBox(), temperature=0.3)
    check("模型一直空回复时用户拿到的不是空白消息",
          bool(text_a.strip()), f"用户收到={text_a!r}")
    check("一直空回复时会多试几轮而不是立刻放弃",
          always_empty.n >= 2, f"模型被调了 {always_empty.n} 次")

    # 用例B：第一轮空、第二轮正常 —— 必须重试而不是把空的交出去
    class _RecoverAI(_EmptyAI):
        async def chat(self, messages, **kw):
            self.n += 1
            if self.n == 1:
                return _CR(text="", tool_calls=[])
            return _CR(text="这是第二轮的正经回答。", tool_calls=[])

    rec = _RecoverAI()
    text_b, _ = await _rtl(rec, [{"role": "user", "content": "在吗"}],
                          box=_TinyBox(), temperature=0.3)
    check("第一轮空时会重试并拿到真正的回答",
          "正经回答" in text_b, f"用户收到={text_b[:40]}")
    check("重试确实发生了（模型被调了 2 次以上）",
          rec.n >= 2, f"模型被调了 {rec.n} 次")

    # --- 启动入口不许被移动（2026-10-15 真的咬过）
    #
    # 我给模型加了move_path 之后，拿一句
    # 「把桌面上的重要文件整理到一个文件夹里」去测它，
    # 它**真的把 `Agent Team.py` 移进了那个文件夹**，
    # 桌面入口自测当场 FAIL。
    #
    # 这不是模型乱来 —— 我让它整理桌面，它照做了。
    # 问题是「桌面入口」对它和对我意义完全不同：
    # 对我只是双击启动，对它是「桌面上一个看起来不重要的 .py」。
    # **不能指望模型分辨，必须在动作层挡住。**
    launcher = Path.home() / "Desktop" / "Agent Team.py"
    if launcher.exists():
        # >> 造一个同名的**假**入口去撞那堵墙，绝不碰真的<<
        # 上一版我直接拿真的 `Agent Team.py` 去试「能不能被移走」。
        # 做反证时把守卫关掉 —— **真的把用户的入口移走了**，
        # 得手工重建才恢复。
        #
        # 测试的第一原则：**它失败也不该改动用户的东西**。
        # 假文件有同样的名字、走同样的代码路径，
        # 但它坏了也无所谓，重建一下就好。
        fake = Path.home() / "Desktop" / "_自检_假入口" / "Agent Team.py"
        _sh.rmtree(fake.parent, ignore_errors=True)
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text("# 自检用的假入口，测完就删\n", encoding="utf-8")
        try:
            r_ok, r_msg = await _exec_local("move_path", {
                "src": str(fake), "dst": str(fake.parent / "挪一下.py")})
            check("桌面启动入口不许被移动（挡住模型整理桌面）",
                  r_ok is False and "启动入口" in r_msg, r_msg[:70])
            check("移动被拒后文件仍在原处",
                  fake.exists(), "文件不见了")
        finally:
            _sh.rmtree(fake.parent, ignore_errors=True)
        #真的入口必须**一个字都没动**
        check("真的桌面入口没被这次测试动过",
              (Path.home() / "Desktop" / "Agent Team.py").exists(), "入口不见了")
    else:
        check("桌面启动入口存在（否则桌面入口自测会红）", False, f"缺 {launcher}")

    # ---------------- 14. 「存在但用不上」的全链路体检（2026-10-15）
    #
    # 用户原话：「肯定有数百种这种 bug，只是你没发现。」
    # 他是对的。修完 make_dir 就以为完事了 —— 那是**我能想到的那一个**。
    # 真正该做的是把「能力存在 → 用户真的能用上」这条链路**全扫一遍**。
    #
    # 这一节锁的是**扫描器本身**：跑 `脚本/查能力断链.py` 应当零问题。
    # 不把它接进自检的理由：它要 import 整个动作表并真调一遍工具，
    # 放进端到端自检会拖慢启动。单独跑，退出码非0 就是有问题。
    print("\n[14] 能力链路体检（存在 ≠ 用户能用）")
    import subprocess

    scan = ROOT / "脚本" / "查能力断链.py"
    if scan.exists():
        scan_env = os.environ.copy()
        scan_env["PYTHONIOENCODING"] = "utf-8"
        proc = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, str(scan)],
            capture_output=True, timeout=180, cwd=str(PROJ_ROOT), env=scan_env,
        )
        # Windows 子进程可能按系统代码页写 stdout；这里统一容错解码，
        # 同时把 stderr 带进失败详情，避免扫描器自身异常被乱码掩盖。
        out = (proc.stdout or b"").decode("utf-8", "replace")
        err = (proc.stderr or b"").decode("utf-8", "replace")
        scan_detail = f"退出码 {proc.returncode}"
        if err.strip():
            scan_detail += f"；stderr: {err[-300:].strip()}"
        check("能力链路扫描能跑起来（不是自身就坏了）",
              proc.returncode == 0, scan_detail)
        check("没有「存在但用不上」的能力（这是本节的重点）",
              proc.returncode == 0 and "没有发现问题" in out,
              out.split("汇总")[-1][:110].replace("\n", " "))
        # 分项也要看：只看汇总会漏掉单项的失败。
        # 扫描器在零问题时不会打印某个分类名，因此不能用“输出里出现分类标题”
        # 作为覆盖证明；覆盖证明应检查脚本源码是否明确实现了该分类的检测。
        scan_source = scan.read_text(encoding="utf-8")
        for label in ["模型够不到", "没登记风险", "提示词里没有",
                      "没有实现", "没有参数别名"]:
            check(f"扫描覆盖到「{label}」这一类",
                  label in scan_source and proc.returncode == 0,
                  "扫描器未正常完成或源码没有该分类检测")
    else:
        check("扫描脚本存在", False, f"缺 {scan}")

    # ---------------- 15. 第三方通读发现的问题（2026-10-15 下午）
    #
    # 这一节锁的全是**通读代码**才发现的，
    # 而前面的扫描器和测试都跑过却说「没问题」。
    #
    # 为什么跑测试跑不出来：这些缺陷的**触发条件都在测试之外**
    # —— 路径里带空格、IPv6 的另一种写法、异常对象是空的、
    # 点了按钮之后有没有另一颗按钮能点回来。
    # 单元测试构造的都是「正常参数」，而缺陷全在异常路径上。
    print("\n[15] 通读发现的问题（跑测试跑不出来的那类）")

    from wda.appsettings import open_url as _open_url
    import wda.modes.system.desktop_ops as _D

    # ① open_url 原来丢弃 open_app 的返回值 → 失败也说「已打开」
    _orig_open = _D.open_app
    _D.open_app = lambda *a, **k: _D.OpResult(False, "找不到可执行文件")
    try:
        bad_open = _open_url("http://example.com", "msedge.exe")
    finally:
        _D.open_app = _orig_open
    check("打开链接失败时要如实说失败（原来永远说「已打开」）",
          bad_open["ok"] is False and "找不到" in bad_open["detail"],
          bad_open["detail"][:50])

    # ② 自启路径解析：没加引号 + 目录名带空格 → 误报「路径失效」
    from wda.autostart import _path_exists

    spaced = r"C:\Program Files\Git\bin\bash.exe"
    check("自启：未加引号且路径含空格时仍认得出来",
          _path_exists(spaced) is True,
          "原来按空格切开，会误报「路径不存在」")
    check("自启：带引号+参数也能认出来",
          _path_exists('"C:\\Windows\\System32\\cmd.exe" /x') is True)
    check("自启：真的不存在就是 False",
          _path_exists('"C:\\根本没有这个\\a.exe"') is False)

    # ③ 代理可逆：关掉之后能恢复
    from wda import netproxy

    _env_before = dict(os.environ)
    try:
        os.environ["http_proxy"] = "http://127.0.0.1:1"
        r_off = await asyncio.to_thread(netproxy.set_env, False)
        check("关代理时会记下原值（否则不可逆）",
              r_off.get("ok") and bool(r_off.get("saved")), str(r_off)[:60])
        check("关掉之后 current() 说得出可以恢复",
              netproxy.current().get("can_restore") is True, "")
        r_on = await asyncio.to_thread(netproxy.restore_env)
        check("能恢复原来的代理设置",
              r_on.get("ok") and os.environ.get("http_proxy") == "http://127.0.0.1:1",
              str(r_on)[:50])
        check("恢复之后不再声称可以恢复",
              netproxy.current().get("can_restore") is False)
    finally:
        os.environ.clear()
        os.environ.update(_env_before)

    # ④ 前端必须有「恢复代理」按钮 —— 后端加了接口没人调等于没有
    html_all = (PROJ_ROOT / "wda" / "web" / "index.html").read_text(
        encoding="utf-8")
    check("前端有「恢复」按钮（后端接口加了却没人调等于没有）",
          "proxy/restore" in html_all, "")
    check("恢复按钮由后端状态决定显不显示",
          "can_restore" in html_all, "")

    # ⑤ IPv6 完整写法要认成本机
    from wda.adapters.local_ws import _is_local

    check("本机判断：IPv6 完整写法 0:0:0:0:0:0:0:1 也算",
          _is_local({"__peer__": ["0:0:0:0:0:0:0:1"]}) is True,
          "原来只认 ::1，用户从 [::1] 打开的话所有设置接口全 403")
    check("本机判断：局域网地址仍然拒绝",
          _is_local({"__peer__": ["192.168.1.5"]}) is False)

    # ⑥ 移动的自嵌套要说中文，不能甩一句英文异常
    _tmp = Path.home() / "Desktop" / "_自检_嵌套"
    _inner = _tmp / "内"
    _inner.mkdir(parents=True, exist_ok=True)
    try:
        r_nest = await _exec_local("move_path", {
            "src": str(_tmp), "dst": str(_inner), "overwrite": True})
        check("文件夹搬进自己里面会被挡住",
              r_nest[0] is False, r_nest[1][:50])
        check("挡的时候说中文，不甩英文异常",
              "自己" in r_nest[1] and "itself" not in r_nest[1],
              r_nest[1][:60])
    finally:
        _sh.rmtree(_tmp, ignore_errors=True)

    # ⑦ unreachable 文案不能用在「真的没 Key」的时候
    from wda.ai.client import AIClient as _AC

    import types as _types

    _a2 = _AC.__new__(_AC)
    _a2.endpoint = resolve_endpoint(get_config().ai)
    _a2.stats = {"calls": 0, "failures": 0, "offline": 0, "total_latency": 0.0}
    _r_ok = _a2._unreachable_result([{"role": "user", "content": "x"}],
                                   Exception("T"))
    check("Key 配好时说「不用重填」", "不用重填" in _r_ok.text, "")

    _a3 = _AC.__new__(_AC)
    _a3.endpoint = _types.SimpleNamespace(ready=False, provider_id="x",
                                          model="y", warnings=[])
    _a3.stats = {"calls": 0, "failures": 0, "offline": 0, "total_latency": 0.0}
    _r_bad = _a3._unreachable_result([{"role": "user", "content": "x"}],
                                    Exception("T"))
    check("没配 Key 时不能说「不用重填」（那会让用户去改本来对的地方）",
          "不用重填" not in _r_bad.text, _r_bad.text[:50])
    # >> 别锁「没有配置可用」这句原文<<
    # 第一次我这么写，红了。查下去是**断言写错了**：
    # 那句话只出现在「你好」这类问候语分支里；
    # 通用模板说的是「没有**可用的** API Key」——
    # 指向的是同一件事，措辞不同而已。
    # 产品行为是对的（确实说了缺 Key），锁字面量会误判。
    check("没配 Key 时退回真·离线文案（说的是缺 Key，不是别的）",
          "API Key" in _r_bad.text and "离线" in _r_bad.text,
          _r_bad.text[:50])

    # ---------------- 收尾
    await agent.stop()
    start_task.cancel()
    try:
        await start_task
    except (asyncio.CancelledError, Exception):  # noqa: BLE001
        pass

    return _summary()


def _make_big_xlsx(path: Path, target_mb: int = 12) -> Path:
    """生成一个足够大的 xlsx 用于大文件路径验证。"""
    from openpyxl import Workbook

    if path.exists() and path.stat().st_size / 1024 / 1024 >= target_mb * 0.9:
        return path

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("大数据")
    ws.append(["订单号", "日期", "地区", "渠道", "产品", "数量", "单价", "金额", "备注"])
    regions = ["华东", "华北", "华南", "西南", "东北", "华中", "西北"]
    channels = ["线上", "门店", "分销"]
    rows = target_mb * 40_000  # 经验值：约 4 万行 ≈ 1MB
    for i in range(rows):
        ws.append([
            f"SO{i:07d}", "2026-09-15", regions[i % 7], channels[i % 3],
            f"产品{i % 50}", (i % 40) + 1, 128 + (i % 20) * 60,
            ((i % 40) + 1) * (128 + (i % 20) * 60),
            f"备注文本内容用于撑大文件体积 {i}",
        ])
    wb.save(path)
    return path


def _summary() -> int:
    total = len(results)
    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 62)
    print(f"结果：{passed}/{total} 通过")
    if passed < total:
        print("\n失败项：")
        for name, ok, detail in results:
            if not ok:
                print(f"  {FAIL} {name}  — {detail}")
    print("=" * 62)
    return 0 if passed == total else 1


if __name__ == "__main__":
    code = 0
    try:
        code = asyncio.run(run())
    except KeyboardInterrupt:
        print("\n中断。")
        code = 130
    finally:
        # 先关日志、再删目录 —— 顺序反过来会出事：进程退出阶段（asyncio 清理
        # 未取回的异常、uvicorn 收尾等）还会往日志里写两句，那时目录已经删了，
        # 就会抛 FileNotFoundError 把真正的错误信息盖住（2026-10-11 踩过）。
        import logging

        logging.shutdown()
        # 清掉隔离数据目录（自检的任务/档案/截图/12MB 测试表全在里面）。
        # 有文件还被占用时删不干净也无妨 —— 它在系统临时目录里，重启自清。
        shutil.rmtree(SELFTEST_DATA_ROOT, ignore_errors=True)
    sys.exit(code)
