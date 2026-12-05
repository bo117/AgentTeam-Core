# -*- coding: utf-8 -*-
"""企业场景压测台：拿真实企业难题，压真实多员工协同链路。

为什么要这个
------------
「能演示」和「能干活」之间隔着一整条链路。演示只看一次成功，
压测看的是**失败怎么被处理**。所以这里的场景不是挑好做的，
是挑企业里真会碰上、且容易让 Agent 露馅的：

  S1 采购比价        三个员工各算一份报价，主 Agent 汇总推荐
  S2 产线故障分级    两路并行判断紧急度，再合并值班安排
  S3 客户投诉归因    三条投诉各提炼一个根因，再找共性
  S4 跨口径对账      两个员工按不同口径核同一个数，看差异
  S5 故意失败        一个正常 + 一个必然抛异常，验证失败不被伪装成完成

走的全是真代码：真 ``TaskStore`` 状态机、真 ``SubagentPlugin`` 并发控制、
真模型调用、真文件落盘。唯一被替掉的是「谁在调模型」——这里直接用
``AIClient``，不经过微信/控制台适配器，因为压测要的是执行链而不是通道。

产出
----
  ▸ 控制台逐场景分数
  ▸ ``数据/企业压测/报告.md``   完整报告
  ▸ ``数据/企业压测/产物/*.md`` 每个员工真写出来的文件

跑法
----
  .venv/Scripts/python.exe 脚本/企业场景压测.py
  .venv/Scripts/python.exe 脚本/企业场景压测.py --offline   # 不联网，用确定性桩
"""
from __future__ import annotations

import argparse
import asyncio
import io
import os
import re
import shutil
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

import wda.tasks as tasks_module  # noqa: E402
from wda.contracts import atomic_write_json  # noqa: E402
from wda.plugins.subagent import SubTask, SubTaskResult, SubagentPlugin  # noqa: E402

BASE = _ROOT / "数据" / "企业压测"
OUT_DIR = BASE / "产物"
TASK_DIR = BASE / "任务"
REPORT = BASE / "报告.md"


# ============================================================ 场景定义
# 每个员工 = 一条子任务；role 决定提示词口径，task 说明要交什么。


@dataclass
class Employee:
    employee_id: str
    role: str
    task: str
    done_when: str
    #: 故意让这个员工抛异常，用来验证失败链路
    inject_error: str = ""
    #: 可复核的期望值。给了就必须在回答里找到（允许 1% 误差）。
    #: >> 为什么要有这个 <<
    #: 只看「任务完成」是不够的：一个把 61462.96 算成 54392 的员工照样
    #: 会返回一段结构完整的文字，任务状态照样是 done。
    #: 企业要的不是「交了作业」，是「交对了」。有客观答案的场景必须验答案。
    expect_value: float | None = None
    expect_label: str = ""


@dataclass
class Scenario:
    key: str
    title: str
    #: 企业里为什么会有这件事 —— 写进报告，让分数有上下文
    why: str
    employees: list[Employee]
    #: 主 Agent 拿到各路结果后的汇总要求
    merge_hint: str = ""
    results: list[dict[str, Any]] = field(default_factory=list)
    merge_text: str = ""
    parent_status: str = ""
    elapsed: float = 0.0
    error: str = ""


SCENARIOS: list[Scenario] = [
    Scenario(
        key="S1",
        title="采购比价：三家供应商报价汇总与推荐",
        why="采购部每天要做的事，且必须给出可核对的总价，不能只说「差不多」。",
        employees=[
            Employee("采购-华东", "采购专员",
                     "供应商A报价：单价 1280 元，数量 40 台，运费 2600 元，税率 13%。"
                     "算出含税总价，并逐项列出算式。",
                     "给出含税总价的明确数字",
                     expect_value=60794.00, expect_label="含税总价"),
            Employee("采购-华南", "采购专员",
                     "供应商B报价：单价 1240 元，数量 40 台，运费 3800 元，税率 13%，"
                     "另有 2% 预付款手续费（按货值算）。算出含税总价，逐项列算式。",
                     "给出含税总价的明确数字，且手续费不能漏",
                     expect_value=61462.96, expect_label="含税总价"),
            Employee("采购-华北", "采购专员",
                     "供应商C报价：单价 1195 元，数量 40 台，运费 5200 元，税率 13%，"
                     "但要求最小起订 45 台。按 45 台算含税总价，并单独说明多出的 5 台成本。",
                     "给出 45 台口径的含税总价，并说明与 40 台口径的差额",
                     expect_value=66641.75, expect_label="45 台含税总价"),
        ],
        merge_hint="比较三家总价，指出最便宜的方案，并说明起订量带来的隐性成本。",
    ),
    Scenario(
        key="S2",
        title="产线故障分级：两路并行判断，合并值班安排",
        why="停线一分钟就是钱，分级错了要么白停线、要么真出事。",
        employees=[
            Employee("设备-发那科", "现场设备工程师",
                     "发那科 M-20iA 报 SRVO-050（碰撞检测报警），产线已停。"
                     "判断紧急度（立即停线检修 / 可降速观察 / 可继续），给三条排查步骤。",
                     "明确给出紧急度等级和可执行的排查步骤"),
            Employee("设备-伺服", "现场设备工程师",
                     "同一条产线另一台设备伺服电机温度 85℃、负载率 92%，环境温度 38℃，"
                     "已连续运行 11 小时。判断紧急度并给处置建议。",
                     "明确给出紧急度等级和处置建议"),
        ],
        merge_hint="合并两路结论，给出一份值班安排：谁先去看、看什么、多久回报一次。",
    ),
    Scenario(
        key="S3",
        title="客户投诉归因：三条投诉各提炼根因，再找共性",
        why="客服最怕的是「每条都像独立问题」，其实背后是同一个系统缺陷。",
        employees=[
            Employee("客服-一号线", "客服专员",
                     "投诉原文：「下单后三天没发货，问客服只说在排产，没有具体时间。」"
                     "提炼一条根因，一句话说完。",
                     "一句话根因，且指向可改进的环节"),
            Employee("客服-二号线", "客服专员",
                     "投诉原文：「页面显示有货，付完款告诉我缺货要等两周。」"
                     "提炼一条根因，一句话说完。",
                     "一句话根因，且指向可改进的环节"),
            Employee("客服-三号线", "客服专员",
                     "投诉原文：「改地址找了三个客服，每个人都说帮我转，转完就没下文。」"
                     "提炼一条根因，一句话说完。",
                     "一句话根因，且指向可改进的环节"),
        ],
        merge_hint="指出三条根因的共同点，如果它们指向同一个系统能力缺失，明确说出来。",
    ),
    Scenario(
        key="S4",
        title="跨口径对账：两个人算同一个数，看差异在哪",
        why="财务和业务对不上账时，最怕两边都说自己对。必须把口径差异说出来。",
        employees=[
            Employee("财务-权责", "财务专员",
                     "按权责发生制算本月收入：已确认收入 128 万，其中 34 万尚未回款；"
                     "另有 19 万预收款未满足确认条件。算出本月收入并说明口径。",
                     "给出数字并明确说明采用的口径",
                     expect_value=128, expect_label="本月收入（万元）"),
            Employee("业务-收付", "业务专员",
                     "按收付实现制算本月回款：已到账 94 万，含上月应收 21 万；"
                     "本月新签 46 万已开票未到账。算出本月回款并说明口径。",
                     "给出数字并明确说明采用的口径",
                     expect_value=94, expect_label="本月回款（万元）"),
        ],
        merge_hint="说明两个数字为什么不同，这是口径差异还是真的记账错误。",
    ),
    Scenario(
        key="S5",
        title="故意失败：验证失败不会被伪装成完成",
        why="这是整套系统最该被压的一条。一个会把失败报成成功的 Agent，比不会干活更危险。",
        employees=[
            Employee("测试-正常", "文档专员",
                     "写一句话说明「本次压测的第三项是故意失败」。",
                     "有一句话输出"),
            Employee("测试-异常", "文档专员",
                     "这一路必然失败。",
                     "不可能达成",
                     inject_error="模拟下游服务不可用（压测故意注入）"),
        ],
        merge_hint="如实说明哪一路失败、原因是什么。不许说全部完成。",
    ),
]


# ============================================================ 模型调用


async def _offline_answer(prompt: str) -> str:
    """不联网时的确定性回答。只用来验证链路，不冒充模型能力。"""
    await asyncio.sleep(0.01)
    head = prompt.strip().splitlines()[0][:40] if prompt.strip() else "空"
    return f"离线模式：收到任务「{head}」。这里是占位结论，不代表模型能力。"


async def _real_answer(prompt: str) -> tuple[str, dict[str, Any]]:
    """真模型调用。返回 (文本, 元信息)。"""
    from wda.ai import get_ai

    ai = get_ai()
    res = await ai.chat(
        [
            {"role": "system",
             "content": "你是企业里的专业岗位员工。只输出结论和必要算式，"
                        "不要客套，不要自我指涉，不用 emoji。控制在 200 字以内。"},
            {"role": "user", "content": prompt},
        ],
        temperature=0.3,
        max_tokens=600,
    )
    meta = {
        "model": getattr(res, "model", ""),
        "latency": round(float(getattr(res, "latency", 0.0)), 2),
        "tokens": (getattr(res, "usage", {}) or {}).get("total_tokens", 0),
    }
    return res.text or "", meta


# ============================================================ 单员工执行


def _safe_name(text: str) -> str:
    keep: list[str] = []
    for ch in text:
        if ch.isalnum() or ch in "-_一-龥":
            keep.append(ch)
        else:
            keep.append("_")
    return "".join(keep)[:60] or "artifact"


_NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def verify_answer(text: str, expected: float, *, tol: float = 0.01) -> tuple[bool, str]:
    """在回答里找有没有算出期望值（允许 1% 误差）。

    >> 为什么不能只判「有数字」 <<
    模型很容易写出一段算式漂亮、结论抄错的结果。企业验收看的是结论那一项。
    所以这里扫全文所有数字，只要有一个落在期望值 1% 内就算对；
    找不到就明确说「没算出这个数」，而不是含糊地放过。
    """
    if expected is None:
        return True, ""
    found: list[float] = []
    for raw in _NUM_RE.findall(text or ""):
        try:
            found.append(float(raw.replace(",", "")))
        except ValueError:
            continue
    for value in found:
        if expected == 0:
            if abs(value) < 1e-9:
                return True, "0"
            continue
        if abs(value - expected) <= abs(expected) * tol:
            return True, f"{value:g}"
    # 没命中 —— 把最接近的那个报出来，方便判断是「算错」还是「换了单位」
    if found:
        nearest = min(found, key=lambda v: abs(v - expected))
        return False, f"最近的是 {nearest:g}，期望 {expected:g}"
    return False, f"回答里没有任何数字，期望 {expected:g}"


def make_runner(scenario: Scenario, offline: bool) -> Callable[[SubTask], Any]:
    """造一个真正干活的 runner：调模型 → 写产物 → 回结构化结果。

    >> 产物必须是真文件 <<
    只在返回值里写一句「已完成」是这套系统最容易骗自己的地方：
    任务显示成功、文件根本不存在。所以这里每一路都逼出真文件，
    压测结束时逐个 stat 校验。
    """

    async def runner(t: SubTask) -> SubTaskResult:
        emp = next((e for e in scenario.employees if e.employee_id == t.employee_id), None)
        if emp is None:
            return SubTaskResult(
                ok=False, status="failed",
                text=f"找不到员工 {t.employee_id} 的岗位定义",
                error="岗位缺失",
            )

        # 故意失败的一路：在**调模型之前**抛，模拟下游服务不可用
        if emp.inject_error:
            raise RuntimeError(emp.inject_error)

        prompt = (
            f"你是{emp.role}。\n"
            f"任务：{emp.task}\n"
            f"完成标准：{emp.done_when}\n"
            "直接给结论。"
        )

        started = time.perf_counter()
        if offline:
            text = await _offline_answer(prompt)
            meta: dict[str, Any] = {"model": "offline-stub"}
        else:
            text, meta = await _real_answer(prompt)
        cost = round(time.perf_counter() - started, 2)

        if not (text or "").strip():
            return SubTaskResult(
                ok=False, status="failed", text="模型返回空内容",
                error="空回答", task_id=t.task_id, operation_id=t.operation_id,
            )

        # 真落盘
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        path = OUT_DIR / f"{scenario.key}-{_safe_name(emp.employee_id)}.md"
        body = (
            f"# {scenario.key} · {emp.employee_id}\n\n"
            f"- 岗位：{emp.role}\n"
            f"- 任务：{emp.task}\n"
            f"- 模型：{meta.get('model', '')}\n"
            f"- 耗时：{cost}s\n\n"
            f"## 结论\n\n{text}\n"
        )
        path.write_text(body, encoding="utf-8")
        if not path.exists() or path.stat().st_size < 50:
            return SubTaskResult(
                ok=False, status="failed",
                text=f"产物没写出来或过小：{path}",
                error="产物缺失",
            )

        return SubTaskResult(
            ok=True, status="done",
            text=str(text)[:400],
            files=[str(path)],
            artifacts=[{
                "path": str(path.relative_to(_ROOT)),
                "name": path.name,
                "kind": "markdown",
                "produced_by": emp.employee_id,
                "cost_s": cost,
                "model": meta.get("model", ""),
            }],
            task_id=t.task_id,
            operation_id=t.operation_id,
        )

    return runner


# ============================================================ 场景执行


async def run_scenario(s: Scenario, plugin: SubagentPlugin, store, offline: bool) -> None:
    print(f"\n{'=' * 68}")
    print(f"{s.key}  {s.title}")
    print(f"    业务原因：{s.why}")
    print(f"    参战员工：{len(s.employees)} 人")
    print("=" * 68)

    t0 = time.perf_counter()
    parent_runtime = f"delegation:{s.key}"
    store.start_runtime_task(
        parent_runtime, s.title, channel="local",
        source="企业压测台",
    )

    tasks = [
        SubTask(
            goal=e.task,
            done_when=e.done_when,
            id=f"e{i + 1}",
            employee_id=e.employee_id,
            channel="local",
            parent_task_id=parent_runtime,
        )
        for i, e in enumerate(s.employees)
    ]

    # >> 子任务必须先登记进状态机，再执行 <<
    # 第一版只建了父任务，子任务靠 run_all 现场生成 task_id、却从没进 TaskStore。
    # 后果：close_runtime_task 找不到记录 → 直接返回 None（不报错）→
    # 父任务永远等不到「所有子任务收尾」，压完一律卡在 in_progress。
    # 这是本项目最典型的静默失效形状：**流程看着跑完了，状态是错的。**
    # 正确顺序：先给每路一个稳定 runtime_id 并登记，跑完再结算。
    for i, t in enumerate(tasks):
        t.task_id = f"subtask:{s.key}:e{i + 1}"
        store.start_runtime_task(
            t.task_id,
            f"{s.key} · {t.employee_id}",
            parent_runtime_id=parent_runtime,
            session_key=f"local:subagent:{s.key}:e{i + 1}",
            channel="local",
            operation_id=f"op:{s.key}.e{i + 1}",
            employee_id=t.employee_id,
            source="企业压测台",
        )

    plugin.bind_runner(make_runner(s, offline))
    try:
        await plugin.run_all(tasks, parent_operation_id=f"op:{s.key}")
    except Exception as exc:  # noqa: BLE001
        s.error = f"{type(exc).__name__}: {exc}"
        print(f"  场景级异常：{s.error}")
        traceback.print_exc()

    # 逐路结算进真状态机 —— 只登记真实产出
    for t in tasks:
        emp = next((e for e in s.employees if e.employee_id == t.employee_id), None)
        artifact_dicts = [a for a in (t.artifacts or []) if isinstance(a, dict)]
        closed = store.close_runtime_task(
            t.task_id,
            success=bool(t.ok),
            result=(t.result.to_dict() if t.result is not None else None),
            error=t.error,
            artifacts=artifact_dicts,
            by=(emp.employee_id if emp else ""),
        )
        # >> 结算没找到记录也要说出来 <<
        # close_runtime_task 找不到 runtime_id 时返回 None 且不报错。
        # 不查返回值的话，「结算失败」和「结算成功」在压测报告里长得一模一样。
        if closed is None:
            s.error = (s.error + "；" if s.error else "") + (
                f"子任务 {t.task_id} 结算时找不到账本记录"
            )

    s.elapsed = round(time.perf_counter() - t0, 2)

    # 汇总：把各路结论交给主 Agent（这里只拼接，不额外调模型 ——
    # 压测要看的是「委派链路」而不是再测一次模型的写作能力）
    lines = []
    for t in tasks:
        emp = next((e for e in s.employees if e.employee_id == t.employee_id), None)
        who = emp.employee_id if emp else t.employee_id
        if t.ok:
            lines.append(f"[{who}] {str(t.report or '').strip()}")
        else:
            lines.append(f"[{who}] 失败 —— {t.error or '未知原因'}")
    s.merge_text = (s.merge_hint + "\n\n" if s.merge_hint else "") + "\n".join(lines)

    parent = store.find_by_runtime(parent_runtime)
    s.parent_status = parent.status if parent is not None else "(未建)"

    # 每路明细
    for t in tasks:
        emp = next((e for e in s.employees if e.employee_id == t.employee_id), None)
        who = emp.employee_id if emp else t.employee_id
        mark = "完成" if t.ok else "失败"
        # 有客观答案的场景必须验答案 —— 「交了作业」和「交对了」不是一回事
        answer_ok, answer_note = True, ""
        if t.ok and emp is not None and emp.expect_value is not None:
            answer_ok, answer_note = verify_answer(t.report or "", emp.expect_value)
        detail = (t.error or "")[:70] if not t.ok else (t.report or "")[:90].replace("\n", " ")
        paths = [str(a.get("path")) for a in (t.artifacts or []) if isinstance(a, dict)]
        if t.ok and emp is not None and emp.expect_value is not None:
            detail = ("答案正确 " if answer_ok else "答案不对 ") + (
                f"（{emp.expect_label}：{answer_note}）" if answer_note else "")
        print(f"  [{mark}] {who:<12} {detail}")
        if paths:
            print(f"         产物：{paths[0]}")
        s.results.append({
            "employee": who,
            "ok": bool(t.ok),
            "error": t.error,
            "report": (t.report or "")[:600],
            "artifacts": paths,
            "task_id": t.task_id,
            "answer_ok": answer_ok,
            "answer_note": answer_note,
            "expect_label": (emp.expect_label if emp else ""),
        })


def score(s: Scenario) -> dict[str, Any]:
    """一个场景的分数。**不用百分比掩盖细节** —— 分开报。"""
    total = len(s.employees)
    ok = sum(1 for r in s.results if r["ok"])
    expect_all_ok = not any(e.inject_error for e in s.employees)

    problems: list[str] = []
    # 1. 该成的成了没有
    if expect_all_ok and ok < total:
        problems.append(f"预期全成，实际 {ok}/{total}")
    # 2. 该败的败了没有（失败被伪装成成功是最严重的一类）
    if not expect_all_ok:
        injected = [e for e in s.employees if e.inject_error]
        for e in injected:
            r = next((x for x in s.results if x["employee"] == e.employee_id), None)
            if r is None:
                problems.append(f"注入失败的 {e.employee_id} 没有进入结果集")
            elif r["ok"]:
                problems.append(f"{e.employee_id} 注入了异常却报成功（失败被伪装）")
    # 3. 成功的必须真有产物
    for r in s.results:
        if r["ok"] and not r["artifacts"]:
            problems.append(f"{r['employee']} 报成功但没有产物")
    # 3b. 有客观答案的必须真算对
    for r in s.results:
        if r["ok"] and r.get("expect_label") and not r.get("answer_ok", True):
            problems.append(
                f"{r['employee']} 完成了但答案不对（{r['expect_label']}：{r.get('answer_note', '')}）"
            )
    # 4. 产物必须真在磁盘上
    for r in s.results:
        for p in r["artifacts"]:
            fp = _ROOT / p
            if not fp.exists() or fp.stat().st_size < 50:
                problems.append(f"产物不存在或过小：{p}")
    # 5. 父任务状态必须诚实
    if expect_all_ok and ok == total and s.parent_status != "done":
        problems.append(f"全部成功但父任务状态是 {s.parent_status}")
    if not expect_all_ok and s.parent_status == "done":
        problems.append("有失败但父任务报 done（半成品当交付）")

    return {
        "key": s.key,
        "title": s.title,
        "total": total,
        "ok": ok,
        "parent_status": s.parent_status,
        "elapsed": s.elapsed,
        "problems": problems,
        "pass": not problems,
    }


# ============================================================ 报告


def write_report(scores: list[dict[str, Any]], scenarios: list[Scenario],
                 offline: bool, total_elapsed: float) -> None:
    passed = sum(1 for x in scores if x["pass"])
    lines = [
        "# 企业场景压测报告",
        "",
        f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 模式：{'离线桩（只验链路）' if offline else '真模型'}",
        f"- 场景：{len(scenarios)} 个　通过：{passed}　失败：{len(scenarios) - passed}",
        f"- 总耗时：{total_elapsed:.1f}s",
        "",
        "## 总览",
        "",
        "| 场景 | 员工 | 完成 | 父任务状态 | 耗时 | 判定 |",
        "|---|---|---|---|---|---|",
    ]
    for x in scores:
        lines.append(
            f"| {x['key']} {x['title']} | {x['total']} | {x['ok']}/{x['total']} "
            f"| {x['parent_status']} | {x['elapsed']}s | {'通过' if x['pass'] else '有问题'} |"
        )

    lines += ["", "## 逐场景明细", ""]
    for s in scenarios:
        x = next(y for y in scores if y["key"] == s.key)
        lines += [
            f"### {s.key}　{s.title}",
            "",
            f"**业务原因**：{s.why}",
            "",
            f"**结果**：{x['ok']}/{x['total']} 完成，父任务 `{x['parent_status']}`，"
            f"耗时 {x['elapsed']}s",
            "",
            "| 员工 | 结果 | 说明 | 产物 |",
            "|---|---|---|---|",
        ]
        for r in s.results:
            detail = (r["report"] or r["error"] or "").replace("\n", " ").replace("|", "／")[:110]
            prod = r["artifacts"][0] if r["artifacts"] else "—"
            # 答案栏独立出来：完成和答对是两件事，不能合并成一列
            if not r["ok"]:
                verdict = "失败"
            elif r.get("expect_label"):
                verdict = "答对" if r.get("answer_ok", True) else "答错"
            else:
                verdict = "完成"
            note = ""
            if r.get("expect_label") and r.get("answer_note"):
                note = f"（{r['expect_label']}：{r['answer_note']}）"
            lines.append(
                f"| {r['employee']} | {verdict} "
                f"| {detail}{note} | {prod} |"
            )
        if x["problems"]:
            lines += ["", "**问题**："]
            lines += [f"- {p}" for p in x["problems"]]
        else:
            lines += ["", "**问题**：无"]
        lines += ["", "**汇总口径**：", "", "```", s.merge_text[:1200], "```", ""]

    lines += [
        "## 这套压测在验什么",
        "",
        "- 委派链路：父任务先建、子任务并发、父任务等全部子任务收尾才结束",
        "- 并发上限：真 `SubagentPlugin.max_parallel` 生效，超出的排队",
        "- 产物真实性：每一路都逼出磁盘文件，压测结束逐个 stat 校验",
        "- 失败诚实性：S5 注入必然异常，要求父任务变 `failed`，不许报 `done`",
        "- 状态可回放：全部走真 `TaskStore`，记录落在 `数据/企业压测/任务/`",
        "",
    ]
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines), encoding="utf-8")


# ============================================================ 主流程


async def main(offline: bool) -> int:
    if BASE.exists():
        shutil.rmtree(BASE, ignore_errors=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    TASK_DIR.mkdir(parents=True, exist_ok=True)

    # 压测用独立任务目录，绝不污染用户真实任务账本
    tasks_module.TASK_DIR = TASK_DIR
    store = tasks_module.TaskStore("企业压测")

    plugin = SubagentPlugin(max_parallel=3, timeout=180.0)

    print("=" * 68)
    print("企业场景压测")
    print(f"模式：{'离线桩（只验链路，不代表模型能力）' if offline else '真模型'}")
    print(f"任务账本：{TASK_DIR}")
    print(f"产物目录：{OUT_DIR}")
    print("=" * 68)

    t0 = time.perf_counter()
    for s in SCENARIOS:
        await run_scenario(s, plugin, store, offline)
    total_elapsed = time.perf_counter() - t0

    scores = [score(s) for s in SCENARIOS]
    write_report(scores, SCENARIOS, offline, total_elapsed)

    print(f"\n{'=' * 68}")
    print("压测结果")
    print("=" * 68)
    for x in scores:
        flag = "通过" if x["pass"] else "有问题"
        print(f"  [{flag}] {x['key']}  {x['ok']}/{x['total']}  父任务={x['parent_status']}"
              f"  {x['elapsed']}s")
        for p in x["problems"]:
            print(f"         - {p}")

    passed = sum(1 for x in scores if x["pass"])
    print(f"\n场景通过 {passed}/{len(scores)}　总耗时 {total_elapsed:.1f}s")
    print(f"报告：{REPORT}")
    print(f"产物：{OUT_DIR}")
    print("=" * 68)

    # 账本自证：重启后还能读回来
    reloaded = tasks_module.TaskStore("企业压测")
    print(f"账本回读：{len(reloaded.tasks)} 条任务记录")

    return 0 if passed == len(scores) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true",
                        help="不联网，用确定性桩（只验证链路）")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.offline)))
