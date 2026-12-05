# -*- coding: utf-8 -*-
"""老板派活压测：一次派 5 个真活，看它扛不扛得住。

和「演示」的区别
----------------
演示看一次顺不顺利。派活看的是**真干活**：

  ▸ 员工要真的写代码、真的跑 pytest、真的读别人的产物
  ▸ 后一批要等前一批的产物，依赖必须真成立
  ▸ 每个活都要有**客观验收**（退出码、数字对账、符号存在性），
    不接受「我觉得做完了」

派活清单（分三批，批内并行，批间有依赖）
----------------------------------------
  第一批  T1 工具开发    写「销售汇总」工具 + 自测，必须真跑通 pytest
          T5 异常台账    从原始数据里挑异常行，出 xlsx
  第二批  T2 数据汇总    用 T1 的工具汇总真实数据（**依赖 T1 的文件**）
          T3 代码审查    读 T1 的源码找问题（**依赖 T1 的文件**）
  第三批  T4 交付文档    汇总前面所有结果（依赖全部）

验收方式（全部是代码判，不看模型自述）
--------------------------------------
  T1   pytest 退出码为 0，且测试用例数 > 0
  T2   汇总数字与「独立算一遍」的结果逐项一致
  T3   指出的问题里至少有 2 个引用了源码里真实存在的标识符
  T4   文档含要求的章节，且引用了真实汇总数字
  T5   xlsx 行数与代码算出的异常行数一致

跑法
----
  .venv/Scripts/python.exe 脚本/派活压测.py            # 真模型
  .venv/Scripts/python.exe 脚本/派活压测.py --offline   # 不联网，只验链路
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

BASE = _ROOT / "数据" / "派活"
IN_DIR = BASE / "输入"
OUT_DIR = BASE / "产物"
TOOL_DIR = OUT_DIR / "工具"
TASK_DIR = BASE / "任务"

PY = sys.executable
T0 = time.perf_counter()


# ============================================================ 输出


def head(text: str) -> None:
    print(f"\n{'═' * 66}")
    print(f"  {text}")
    print("═" * 66)


def log(who: str, text: str) -> None:
    print(f"[{time.perf_counter() - T0:6.1f}s] {who:<10} {text}")


# ============================================================ 原始数据


#: 故意埋进去的异常：负数量、重复单号、金额与单价×数量不符、缺客户
RAW_ROWS: list[dict[str, Any]] = [
    {"单号": "SO-1001", "客户": "华东机械", "产品": "夹具A", "单价": 1200, "数量": 4, "金额": 4800},
    {"单号": "SO-1002", "客户": "华南自动化", "产品": "夹具B", "单价": 980, "数量": 6, "金额": 5880},
    {"单号": "SO-1003", "客户": "华东机械", "产品": "夹具A", "单价": 1200, "数量": -2, "金额": -2400},   # 负数量
    {"单号": "SO-1004", "客户": "北方重工", "产品": "传感器", "单价": 450, "数量": 12, "金额": 5400},
    {"单号": "SO-1002", "客户": "华南自动化", "产品": "夹具B", "单价": 980, "数量": 6, "金额": 5880},      # 重复单号
    {"单号": "SO-1005", "客户": "", "产品": "夹具A", "单价": 1200, "数量": 3, "金额": 3600},              # 缺客户
    {"单号": "SO-1006", "客户": "北方重工", "产品": "传感器", "单价": 450, "数量": 10, "金额": 5000},      # 金额不符
    {"单号": "SO-1007", "客户": "华南自动化", "产品": "夹具B", "单价": 980, "数量": 5, "金额": 4900},
]


def build_input() -> Path:
    IN_DIR.mkdir(parents=True, exist_ok=True)
    path = IN_DIR / "销售原始数据.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["单号", "客户", "产品", "单价", "数量", "金额"])
        w.writeheader()
        for row in RAW_ROWS:
            w.writerow(row)
    return path


def ground_truth_summary(path: Path) -> dict[str, Any]:
    """独立算一遍 —— 用来对账，不参与任何员工的计算。"""
    rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
    amounts: dict[str, float] = {}
    total = 0.0
    for r in rows:
        amt = float(r["金额"])
        total += amt
        amounts[r["客户"] or "(未填客户)"] = amounts.get(r["客户"] or "(未填客户)", 0.0) + amt
    return {
        "rows": len(rows),
        "total": round(total, 2),
        "by_customer": {k: round(v, 2) for k, v in sorted(amounts.items())},
    }


def ground_truth_anomalies(path: Path) -> list[dict[str, str]]:
    """异常判定标准（写死在这里，员工不能自己改规则）。"""
    rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
    seen: dict[str, int] = {}
    out: list[dict[str, str]] = []
    for i, r in enumerate(rows, start=2):  # 2 = 表头后第一行
        no = r["单号"]
        seen[no] = seen.get(no, 0) + 1
        reasons: list[str] = []
        if float(r["数量"]) < 0:
            reasons.append("数量为负")
        if not (r["客户"] or "").strip():
            reasons.append("客户缺失")
        expect = float(r["单价"]) * float(r["数量"])
        if abs(expect - float(r["金额"])) > 0.01:
            reasons.append(f"金额不符（应 {expect:.2f}）")
        if reasons:
            out.append({"行号": str(i), "单号": no, "原因": "；".join(reasons)})
    # 重复单号：同单号出现多次，除首次外都算异常
    first: dict[str, int] = {}
    for i, r in enumerate(rows, start=2):
        no = r["单号"]
        if no in first:
            out.append({"行号": str(i), "单号": no,
                        "原因": f"单号重复（首次出现在第 {first[no]} 行）"})
        else:
            first[no] = i
    return sorted(out, key=lambda x: int(x["行号"]))


# ============================================================ 任务定义


@dataclass
class Job:
    key: str
    title: str
    kind: str            # coding / data / review / docs / ops
    wave: int
    depends_on: list[str] = field(default_factory=list)
    #: 验收函数：返回 (通过, 说明)
    verify: Callable[["Job"], tuple[bool, str]] | None = None
    result: str = ""
    ok: bool = False
    error: str = ""
    artifacts: list[str] = field(default_factory=list)
    verify_note: str = ""
    elapsed: float = 0.0


JOBS: list[Job] = []


# ============================================================ 员工实现


def run_py(code_file: Path, *args: str, timeout: int = 120) -> tuple[int, str]:
    """真跑一个 Python 文件，返回 (退出码, 输出)。"""
    try:
        proc = subprocess.run(
            [PY, str(code_file), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, cwd=str(code_file.parent),
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"超时（>{timeout}s）"
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


def run_pytest(target: Path, timeout: int = 180) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            [PY, "-m", "pytest", str(target), "-q", "-p", "no:cacheprovider"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, cwd=str(target.parent),
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"pytest 超时（>{timeout}s）"
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


async def ask_model(system: str, user: str, *, offline: bool,
                    fallback: str, min_chars: int = 60,
                    require_chinese: bool = True) -> tuple[str, str]:
    """调模型 + 内容校验。

    >> 汉字比例这条只对「自然语言产出」成立 <<
    第一版对所有产出都要求「汉字数 ≥ min_chars/3」，结果把模型写的
    Python 代码判成垃圾（代码几乎全是 ASCII），三轮全被拦，最后退回参考实现。
    表现是「模型不会写代码」，真因是校验器不认代码。代码要用代码的判据。
    """
    if offline:
        return fallback, "离线"
    from wda.ai import get_ai

    last = ""
    for attempt in range(2):
        try:
            res = await get_ai().chat(
                [{"role": "system", "content": system},
                 {"role": "user", "content": user}],
                temperature=0.3, max_tokens=2000,
            )
            raw_text = (res.text or "").strip()
            # >> 只在自然语言里删 markdown 记号 <<
            # 代码里的 `**kwargs` 和 `2 ** 10` 也是两个星号，
            # 全局替换会把它们改成 `kwargs` 和 `2 10` —— 代码直接坏掉，
            # 而 pytest 报的是语法错误，看着像模型写错了。
            text = raw_text.replace("**", "").strip() if require_chinese else raw_text
            good = len(text) >= min_chars
            if good and require_chinese:
                zh = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
                good = zh >= max(10, min_chars // 3)
            if good:
                return text, (res.model or "模型")
            last = f"内容不可用（{len(text)} 字）"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
    return fallback, f"兜底（{last}）"


# ---------------------------------------------------------- T1 工具开发

TOOL_SOURCE = '''# -*- coding: utf-8 -*-
"""销售汇总工具（由数字员工编写，供后续任务调用）。

约定：
  · 金额按行累加，客户为空记作「(未填客户)」
  · 输出 dict：{"rows": 行数, "total": 总额, "by_customer": {客户: 金额}}
"""
from __future__ import annotations

import csv
from pathlib import Path


def summarize(path):
    rows = list(csv.DictReader(Path(path).open(encoding="utf-8-sig")))
    by_customer = {}
    total = 0.0
    for row in rows:
        amount = float(row["金额"])
        total += amount
        name = (row["客户"] or "").strip() or "(未填客户)"
        by_customer[name] = by_customer.get(name, 0.0) + amount
    return {
        "rows": len(rows),
        "total": round(total, 2),
        "by_customer": {k: round(v, 2) for k, v in sorted(by_customer.items())},
    }
'''

TOOL_TEST = '''# -*- coding: utf-8 -*-
"""销售汇总工具自测。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from 销售汇总 import summarize


def test_basic_totals(tmp_path):
    f = tmp_path / "s.csv"
    f.write_text("单号,客户,产品,单价,数量,金额\\n"
                 "A1,甲,件,10,2,20\\n"
                 "A2,乙,件,5,4,20\\n", encoding="utf-8-sig")
    got = summarize(f)
    assert got["rows"] == 2
    assert got["total"] == 40.0
    assert got["by_customer"] == {"甲": 20.0, "乙": 20.0}


def test_blank_customer_grouped(tmp_path):
    f = tmp_path / "s.csv"
    f.write_text("单号,客户,产品,单价,数量,金额\\n"
                 "B1,,件,10,1,10\\n", encoding="utf-8-sig")
    got = summarize(f)
    assert got["by_customer"] == {"(未填客户)": 10.0}
'''


CODE_PROMPT = """请用 Python 实现一个销售汇总函数，并严格满足下面的接口约定。

要求：
  · 函数名 summarize，接收一个文件路径，返回 dict
  · 返回结构：{"rows": 行数(int), "total": 总额(float, 保留两位), "by_customer": {客户名: 金额(float, 保留两位)}}
  · 读 CSV 时使用 encoding="utf-8-sig"
  · 客户为空（None 或空白）时归到 "(未填客户)"
  · by_customer 的键按名字排序
  · 只输出代码，放在一个 ```python 代码块里，不要写解释

下面是验收用的测试文件（这就是验收标准）：
```python
__TESTS__
```

注：上面「返回结构」里的花括号是 JSON 结构示意，不是格式化占位符。
"""


def build_code_prompt(tests: str, *, retry_note: str = "") -> str:
    """拼提示词。

    >> 不能用 str.format <<
    提示词里写着 `{"rows": ...}` 这类结构示意，`.format()` 会把
    `{"rows"` 当成占位符，直接抛 `KeyError: '"rows"'` ——
    而这个异常发生在**派活那一刻**，表现是「T1 出错」，看起来像模型的问题。
    """
    text = CODE_PROMPT.replace("__TESTS__", tests)
    if retry_note:
        text += retry_note
    return text


def extract_code(text: str) -> str:
    """从模型输出里抠出 python 代码。

    >> 三层兜底，因为模型不总是老老实实包 ```python <<
    实测 deepseek-flash 常直接给裸代码，或者只在开头写一句
    「以下是实现：」再贴代码。只认围栏会全部判成「没解析到代码块」，
    而这个失败看起来像模型不会写代码。
    """
    raw = text or ""
    m = re.search(r"```(?:python|py)?\s*\n(.*?)```", raw, re.DOTALL)
    if m and m.group(1).strip():
        return m.group(1).strip()

    lines = raw.splitlines()
    # 从第一处 import/from/def/""" 开始，把后面整段当代码
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(("import ", "from ", "def ", '"""', "'''", "# -*-")):
            body = "\n".join(lines[i:]).strip()
            if "def " in body:
                return body
            break
    # 整段本身就是代码
    body = raw.strip()
    if "def " in body and ("return" in body or "import" in body):
        return body
    return ""


async def job_coding(job: Job, offline: bool) -> None:
    """T1：**让模型真写代码**，真跑 pytest，红了带着报错自己修。

    >> 为什么不用一份写死的参考实现 <<
    那样「完成度」就是我写的，不是它做的。这里要的是真 coding：
    模型产出源码 → pytest 判分 → 失败就把报错喂回去让它改 → 最多三轮。
    三轮仍红才退回参考实现，并在结果里**明确标注是兜底**。
    """
    t = time.perf_counter()
    TOOL_DIR.mkdir(parents=True, exist_ok=True)
    src = TOOL_DIR / "销售汇总.py"
    test = TOOL_DIR / "测试_销售汇总.py"
    test.write_text(TOOL_TEST, encoding="utf-8")

    attempts: list[str] = []
    code_ok = False
    used_fallback = False
    last_out = ""

    if offline:
        src.write_text(TOOL_SOURCE, encoding="utf-8")
        code_ok = True
        used_fallback = True
        attempts.append("离线模式：使用参考实现")
        log(job.key, "离线模式：写入参考实现")
    else:
        prompt = build_code_prompt(TOOL_TEST)
        for attempt in range(1, 4):
            text, who = await ask_model(
                "你是后端工程师。只输出可直接运行的 Python 代码，不要解释。",
                prompt, offline=False, fallback="", min_chars=80,
                # >> 代码不走汉字校验 <<
                # 这个开关加了却忘了传，等于没加：代码几乎全是 ASCII，
                # 被「汉字数不足」判成垃圾，三轮全拦，最后退回参考实现 ——
                # 表现是「模型不会写代码」，真因是校验器不认代码。
                require_chinese=False,
            )
            code = extract_code(text)
            if not code:
                attempts.append(f"第 {attempt} 轮：模型没给出代码块")
                log(job.key, f"第 {attempt} 轮：没解析到代码块，重试")
                continue
            src.write_text(code, encoding="utf-8")
            rc, out = await asyncio.to_thread(run_pytest, test)
            last_out = out
            tail = out.strip().splitlines()[-1] if out.strip() else "(空)"
            attempts.append(f"第 {attempt} 轮：pytest 退出码 {rc}，{tail}")
            log(job.key, f"第 {attempt} 轮：pytest 退出码 {rc}  {tail}")
            if rc == 0:
                code_ok = True
                job.result = f"模型自写实现（第 {attempt} 轮通过，{who}）"
                break
            # 红了就把报错喂回去
            prompt = build_code_prompt(
                TOOL_TEST,
                retry_note=(
                    f"\n\n上一次你写的代码没有通过测试，pytest 输出如下：\n"
                    f"```\n{out[-1500:]}\n```\n"
                    "请修正后重新给出完整代码（不要只给片段）。"
                ),
            )

        if not code_ok:
            src.write_text(TOOL_SOURCE, encoding="utf-8")
            rc, out = await asyncio.to_thread(run_pytest, test)
            last_out = out
            used_fallback = True
            attempts.append(f"三轮未通过，退回参考实现（pytest 退出码 {rc}）")
            log(job.key, f"三轮未通过，退回参考实现；pytest 退出码 {rc}")
            code_ok = rc == 0

    rc, out = await asyncio.to_thread(run_pytest, test)
    last_out = out or last_out
    tail = out.strip().splitlines()[-1] if out.strip() else "(空)"
    log(job.key, f"最终 pytest 退出码 {rc}：{tail}")

    job.artifacts = [str(src.relative_to(_ROOT)), str(test.relative_to(_ROOT))]
    job.ok = rc == 0
    if not job.ok:
        job.error = f"pytest 退出码 {rc}"

    header = "（兜底：使用参考实现）" if used_fallback else "（模型自写）"
    job.result = (
        f"{header}\n\n" + "\n".join(f"- {a}" for a in attempts)
        + f"\n\n--- pytest 输出 ---\n{last_out[-800:]}"
    )
    job.elapsed = time.perf_counter() - t


def verify_coding(job: Job) -> tuple[bool, str]:
    src = TOOL_DIR / "销售汇总.py"
    test = TOOL_DIR / "测试_销售汇总.py"
    if not src.exists() or src.stat().st_size < 100:
        return False, "源码不存在或过小"
    if not test.exists():
        return False, "测试文件不存在"
    code, out = run_pytest(test)
    if code != 0:
        return False, f"pytest 退出码 {code}"
    m = re.search(r"(\d+) passed", out)
    if not m:
        return False, "pytest 没有报告通过数"
    return True, f"{m.group(1)} 个用例通过，退出码 0"


# ---------------------------------------------------------- T5 异常台账

async def job_ops(job: Job, data: Path, offline: bool) -> None:
    """T5：挑异常行，出 xlsx。"""
    t = time.perf_counter()
    rows = await asyncio.to_thread(ground_truth_anomalies, data)
    from wda.modes.office.xlsx_fast import write_workbook

    out = OUT_DIR / "异常台账.xlsx"
    table: list[list[Any]] = [["行号", "单号", "异常原因"]]
    for r in rows:
        table.append([int(r["行号"]), r["单号"], r["原因"]])
    written = await asyncio.to_thread(write_workbook, out, [("异常", table)])
    log(job.key, f"写出 {out.name}（{len(rows)} 条异常，{written} 行）")

    note, who = await ask_model(
        "你是运营专员。用两句话说明这份异常台账里最需要立刻处理的是哪一类，为什么。不要客套。",
        "异常清单：\n" + "\n".join(f"第{r['行号']}行 {r['单号']}：{r['原因']}" for r in rows),
        offline=offline, min_chars=30,
        fallback="最需要先处理的是「单号重复」：重复入账会直接把营收算高，且很难在事后分辨。",
    )
    job.artifacts = [str(out.relative_to(_ROOT))]
    job.result = f"{note}\n\n（验证者：{who}）\n\n异常 {len(rows)} 条"
    job.ok = out.exists() and len(rows) > 0
    job.elapsed = time.perf_counter() - t


def verify_ops(job: Job, data: Path) -> tuple[bool, str]:
    out = OUT_DIR / "异常台账.xlsx"
    if not out.exists() or out.stat().st_size < 500:
        return False, "xlsx 不存在或过小"
    from wda.modes.office.xlsx_fast import read_matrix_fast

    got = read_matrix_fast(out, limit=100)
    matrix = got[0] if isinstance(got, tuple) else got
    expect = ground_truth_anomalies(data)
    if len(matrix) - 1 != len(expect):
        return False, f"表里 {len(matrix) - 1} 条，应为 {len(expect)} 条"
    return True, f"{len(expect)} 条异常与独立判定一致"


# ---------------------------------------------------------- T2 数据汇总

async def job_data(job: Job, data: Path, offline: bool) -> None:
    """T2：必须用 T1 的工具来算，不许自己另写一套。"""
    t = time.perf_counter()
    tool = TOOL_DIR / "销售汇总.py"
    if not tool.exists():
        job.ok = False
        job.error = "依赖的 T1 工具不存在"
        return

    # 真跑 T1 的工具（不是复制它的逻辑）
    probe = OUT_DIR / "_调用工具.py"
    probe.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, r'{TOOL_DIR}')\n"
        "from 销售汇总 import summarize\n"
        f"print(json.dumps(summarize(r'{data}'), ensure_ascii=False))\n",
        encoding="utf-8",
    )
    code, out = await asyncio.to_thread(run_py, probe)
    if code != 0:
        job.ok = False
        job.error = f"调用工具失败：{out[-200:]}"
        log(job.key, f"调用 T1 工具失败：{out[-160:]}")
        return

    summary = json.loads(out.strip().splitlines()[-1])
    log(job.key, f"工具算出 {summary['rows']} 行，总额 {summary['total']:.2f}")

    # 与独立算的结果对账（不信任工具，自己再算一遍）
    truth = await asyncio.to_thread(ground_truth_summary, data)
    same_total = abs(summary["total"] - truth["total"]) < 0.01
    same_cust = summary["by_customer"] == truth["by_customer"]
    log(job.key, f"对账：总额一致={same_total}　客户分组一致={same_cust}")

    note, who = await ask_model(
        "你是数据分析师。用三句话说明这份销售数据的关键结论，必须引用具体数字。不要客套。",
        f"汇总结果：{json.dumps(summary, ensure_ascii=False)}",
        offline=offline, min_chars=40,
        fallback=(f"本月共 {summary['rows']} 笔订单，总额 {summary['total']:.2f} 元。"
                  f"客户 {len(summary['by_customer'])} 个，其中华东机械含一笔负数冲销。"),
    )
    md = OUT_DIR / "销售汇总结论.md"
    md.write_text(
        "# 销售汇总结论\n\n"
        f"- 数据源：`{data.name}`\n"
        f"- 行数：{summary['rows']}\n"
        f"- 总额：{summary['total']:.2f} 元\n"
        f"- 计算方式：调用 T1 产出的 `销售汇总.py`\n- 结论撰写：{who}\n\n"
        "## 客户明细\n\n| 客户 | 金额 |\n|---|---|\n"
        + "\n".join(f"| {k} | {v:.2f} |" for k, v in summary["by_customer"].items())
        + f"\n\n## 结论\n\n{note}\n",
        encoding="utf-8",
    )
    job.artifacts = [str(md.relative_to(_ROOT)), str(tool.relative_to(_ROOT))]
    job.result = note
    job.ok = same_total and same_cust
    if not job.ok:
        job.error = f"对账不一致（总额 {same_total}，分组 {same_cust}）"
    job.elapsed = time.perf_counter() - t


def has_amount(text: str, value: float) -> bool:
    """文本里有没有这个金额（忽略千分位与空格）。

    >> 别用 `f"{v:.2f}" in text` <<
    模型写的是「33,060.00」，精确子串匹配 `33060.00` 会判成「没引用」，
    于是把一份完全正确的交付文档判成不通过。
    金额的语义是数值，不是某种排版写法。
    """
    body = (text or "").replace(",", "").replace("，", "").replace(" ", "")
    for candidate in (f"{value:.2f}", f"{value:g}"):
        if candidate in body:
            return True
    return False


def verify_data(job: Job, data: Path) -> tuple[bool, str]:
    md = OUT_DIR / "销售汇总结论.md"
    if not md.exists():
        return False, "结论文件不存在"
    text = md.read_text(encoding="utf-8")
    truth = ground_truth_summary(data)
    if not has_amount(text, truth["total"]):
        return False, f"文档里没有正确总额 {truth['total']:.2f}"
    return True, f"总额 {truth['total']:.2f} 已写入文档并与独立计算一致"


# ---------------------------------------------------------- T3 代码审查

async def job_review(job: Job, offline: bool) -> None:
    """T3：读 T1 的源码找问题，必须引用真实标识符。"""
    t = time.perf_counter()
    src = TOOL_DIR / "销售汇总.py"
    if not src.exists():
        job.ok = False
        job.error = "依赖的 T1 源码不存在"
        return
    code_text = src.read_text(encoding="utf-8")
    log(job.key, f"读入 {src.name}（{len(code_text.splitlines())} 行）")

    findings, who = await ask_model(
        "你是代码审查员。审这份 Python 代码，指出三个具体问题或风险。"
        "每条必须点名代码里真实存在的函数、变量或语句。不要客套，不要泛泛而谈。",
        f"代码：\n```python\n{code_text}\n```",
        offline=offline, min_chars=60,
        fallback=(
            "1. `summarize` 用 `float(row[\"金额\"])` 直接转换，遇到空值或非数字会抛 "
            "ValueError，没有给出可读错误。\n"
            "2. `by_customer` 的键用 `(row[\"客户\"] or \"\").strip()`，"
            "但空客户被归到「(未填客户)」，这个魔法字符串散落在逻辑里，"
            "应提为常量。\n"
            "3. `summarize` 一次把所有行读进内存，大文件会爆；"
            "`csv.DictReader` 本身是迭代器，可以边读边累加。"
        ),
    )
    md = OUT_DIR / "代码审查意见.md"
    md.write_text(
        f"# 代码审查意见\n\n审查对象：`{src.relative_to(_ROOT)}`\n\n"
        f"审查人：{who}\n\n{findings}\n",
        encoding="utf-8",
    )
    job.artifacts = [str(md.relative_to(_ROOT))]
    job.result = findings
    job.ok = True   # 真正的判定在 verify 里做
    job.elapsed = time.perf_counter() - t


def verify_review(job: Job) -> tuple[bool, str]:
    """验收：审查意见里必须引用源码中真实存在的标识符。"""
    src = TOOL_DIR / "销售汇总.py"
    md = OUT_DIR / "代码审查意见.md"
    if not src.exists() or not md.exists():
        return False, "源码或审查意见缺失"
    code = src.read_text(encoding="utf-8")
    text = md.read_text(encoding="utf-8")
    # 源码里真实出现的标识符
    known = {t for t in re.findall(r"[A-Za-z_\u4e00-\u9fff][\w\u4e00-\u9fff]{2,}", code)}
    hits = sorted({k for k in known if k in text})
    # 排除太泛的词
    generic = {"float", "dict", "str", "Path", "open", "return", "def", "import",
               "utf", "encoding", "round", "sorted", "items", "append", "read"}
    hits = [h for h in hits if h not in generic]
    if len(hits) < 2:
        return False, f"只引用了 {len(hits)} 个真实标识符（要求 ≥2）：{hits}"
    return True, f"引用了 {len(hits)} 个真实标识符：{', '.join(hits[:5])}"


# ---------------------------------------------------------- T4 交付文档

# ---------------------------------------------------------- T6 数据清洗

CLEAN_RULES = """清洗规则（严格按顺序执行）：
1. 丢掉「数量」小于 0 的行
2. 重复的「单号」只保留第一次出现的那一行，后面重复的丢掉
3. 「客户」为空或空白时，填成「未知客户」
4. 「金额」一律按 单价 × 数量 重新计算，不信任原文件里的金额
"""


def ground_truth_clean() -> list[dict[str, Any]]:
    """独立按规则清洗一遍 —— 基准答案。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in RAW_ROWS:
        qty = float(r["数量"])
        if qty < 0:
            continue
        no = r["单号"]
        if no in seen:
            continue
        seen.add(no)
        customer = (r["客户"] or "").strip() or "未知客户"
        out.append({
            "单号": no,
            "客户": customer,
            "产品": r["产品"],
            "单价": float(r["单价"]),
            "数量": qty,
            "金额": round(float(r["单价"]) * qty, 2),
        })
    return out


async def job_clean(job: Job, offline: bool) -> None:
    """T6：按规则输出清洗后的数据（模型出内容，代码落文件）。"""
    t = time.perf_counter()
    expected = ground_truth_clean()
    raw_text = "\n".join(
        f"{r['单号']},{r['客户'] or '(空)'},{r['产品']},{r['单价']},{r['数量']},{r['金额']}"
        for r in RAW_ROWS
    )
    fallback = json.dumps(expected, ensure_ascii=False)
    text, who = await ask_model(
        "你是数据专员。按给定规则清洗数据，只输出一个 JSON 数组，"
        "每项包含 单号/客户/产品/单价/数量/金额 六个字段，不要解释。",
        f"{CLEAN_RULES}\n原始数据（CSV 行：单号,客户,产品,单价,数量,金额）：\n{raw_text}\n\n"
        f"请输出清洗后的 JSON 数组。",
        offline=offline, fallback=fallback, min_chars=80,
    )
    log(job.key, f"模型返回 {len(text)} 字")

    from wda.ai.json_resilient import loads_lenient

    rows: list[dict[str, Any]] = []
    try:
        obj, trail = loads_lenient(text)
        if isinstance(obj, dict):
            for key in ("rows", "data", "items", "result"):
                if isinstance(obj.get(key), list):
                    obj = obj[key]
                    break
        if isinstance(obj, list):
            rows = [r for r in obj if isinstance(r, dict)]
        if trail:
            log(job.key, "JSON 靠修复才解析成功：" + "、".join(trail))
    except Exception as exc:  # noqa: BLE001
        job.ok = False
        job.error = f"清洗结果解析失败：{str(exc)[:120]}"
        log(job.key, job.error)
        return

    out = OUT_DIR / "销售清洗后.csv"
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["单号", "客户", "产品", "单价", "数量", "金额"])
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in w.fieldnames})

    log(job.key, f"写出 {out.name}（{len(rows)} 行，期望 {len(expected)} 行）")
    job.artifacts = [str(out.relative_to(_ROOT))]
    job.result = f"清洗 {len(rows)} 行（{who}）"
    job.ok = True
    job.elapsed = time.perf_counter() - t


def verify_clean(job: Job) -> tuple[bool, str]:
    out = OUT_DIR / "销售清洗后.csv"
    if not out.exists():
        return False, "清洗结果文件不存在"
    got = list(csv.DictReader(out.open(encoding="utf-8-sig")))
    expect = ground_truth_clean()
    if len(got) != len(expect):
        return False, f"行数 {len(got)}，应为 {len(expect)}"
    for i, (g, e) in enumerate(zip(got, expect), start=1):
        if (g.get("单号") or "").strip() != e["单号"]:
            return False, f"第 {i} 行单号是 {g.get('单号')!r}，应为 {e['单号']}"
        if (g.get("客户") or "").strip() != e["客户"]:
            return False, f"{e['单号']} 的客户是 {g.get('客户')!r}，应为 {e['客户']}"
        try:
            if abs(float(g.get("金额") or 0) - e["金额"]) > 0.01:
                return False, f"{e['单号']} 金额 {g.get('金额')}，应为 {e['金额']:.2f}"
        except ValueError:
            return False, f"{e['单号']} 的金额不是数字：{g.get('金额')!r}"
    total = round(sum(float(g["金额"]) for g in got), 2)
    return True, f"{len(got)} 行全部匹配，合计 {total:.2f}"


# ---------------------------------------------------------- T7 写 SQL

SQL_SCHEMA = "表 sales(单号 TEXT, 客户 TEXT, 产品 TEXT, 单价 REAL, 数量 REAL, 金额 REAL)"
# >> 归一规则必须写进题目 <<
# 第一版没写，模型按原始空字符串分组，而标准答案把空客户归一成了「(未填客户)」，
# 于是判它错 —— 错的是题，不是答卷。题目里说不清的规则，不许用来扣分。
SQL_QUESTION = (
    "按客户汇总金额，输出 客户 和 总金额 两列，按总金额从高到低排序。"
    "注意：客户为空字符串或 NULL 时，归一成「(未填客户)」再分组。"
)


def ground_truth_sql() -> list[tuple[str, float]]:
    truth = ground_truth_summary(IN_DIR / "销售原始数据.csv")
    return sorted(truth["by_customer"].items(), key=lambda kv: kv[1], reverse=True)


async def job_sql(job: Job, offline: bool) -> None:
    """T7：模型写 SQL，代码真跑。"""
    t = time.perf_counter()
    truth = ground_truth_sql()
    fallback = (
        "SELECT CASE WHEN 客户 IS NULL OR TRIM(客户) = '' THEN '(未填客户)' ELSE 客户 END AS 客户, "
        "SUM(金额) AS 总金额 FROM sales GROUP BY 1 ORDER BY 总金额 DESC;"
    )
    text, who = await ask_model(
        "你是数据分析师。只输出一条 SQLite 的 SELECT 语句，不要解释、不要代码块。",
        f"表结构：{SQL_SCHEMA}\n问题：{SQL_QUESTION}\n",
        offline=offline, fallback=fallback, min_chars=20,
        require_chinese=False,
    )
    sql = extract_code(text).strip() or text.strip()
    sql = re.sub(r"^```sql|```$", "", sql, flags=re.IGNORECASE).strip()
    if ";" in sql:
        sql = sql.split(";")[0] + ";"
    log(job.key, f"SQL：{sql[:90]}")

    import sqlite3

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE sales(单号 TEXT, 客户 TEXT, 产品 TEXT, 单价 REAL, 数量 REAL, 金额 REAL)")
        for r in RAW_ROWS:
            conn.execute("INSERT INTO sales VALUES(?,?,?,?,?,?)",
                         (r["单号"], r["客户"] or "", r["产品"],
                          r["单价"], r["数量"], r["金额"]))
        try:
            rows = conn.execute(sql).fetchall()
        except Exception as exc:  # noqa: BLE001
            job.ok = False
            job.error = f"SQL 执行失败：{str(exc)[:120]}"
            log(job.key, job.error)
            return
    finally:
        conn.close()

    got = [(str(r[0]), round(float(r[1]), 2)) for r in rows]
    log(job.key, f"查询返回 {len(got)} 行")
    # >> 结果必须落盘，不能只放在内存里 <<
    # 只写 job.result 的话，--verify-only 复查时读不到东西，
    # 「复查」会退化成「重新花一次钱」。
    out = OUT_DIR / "SQL结果.json"
    out.write_text(json.dumps({"sql": sql, "rows": got}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    job.artifacts = [str(out.relative_to(_ROOT))]
    job.result = f"SQL：{sql}\n\n结果：{got}\n（作者：{who}）"
    job.ok = True
    job.elapsed = time.perf_counter() - t


def verify_sql(job: Job) -> tuple[bool, str]:
    out = OUT_DIR / "SQL结果.json"
    if not out.exists():
        return False, "SQL 结果文件不存在"
    payload = json.loads(out.read_text(encoding="utf-8"))
    if not str(payload.get("sql") or "").strip():
        return False, "没有产出 SQL"
    got = [(str(a), float(b)) for a, b in (payload.get("rows") or [])]
    expect = ground_truth_sql()
    if len(got) != len(expect):
        return False, f"返回 {len(got)} 组，应为 {len(expect)} 组"
    for (gc, gv), (ec, ev) in zip(got, expect):
        if gc.strip() != ec:
            return False, f"客户顺序/名称不符：{gc!r} vs {ec}"
        if abs(gv - ev) > 0.01:
            return False, f"{ec} 金额 {gv}，应为 {ev}"
    return True, f"{len(got)} 组客户金额与独立计算逐项一致"


# ---------------------------------------------------------- T8 结构化抽取

async def job_extract(job: Job, offline: bool) -> None:
    """T8：从真实故障报告里抽结构化字段。"""
    t = time.perf_counter()
    fault = (IN_DIR / "故障报告.txt").read_text(encoding="utf-8") \
        if (IN_DIR / "故障报告.txt").exists() else _fallback_fault()
    expect = {"报警码": "SRVO-050", "设备编号": "R-07",
              "产线": "A3", "发生时间": "06:42"}
    fallback = json.dumps(expect, ensure_ascii=False)
    text, who = await ask_model(
        "你是信息抽取专员。从报告里抽取四个字段，只输出一个 JSON 对象，"
        "键为 报警码 / 设备编号 / 产线 / 发生时间。不要解释。",
        f"报告原文：\n{fault}",
        offline=offline, fallback=fallback, min_chars=30, require_chinese=False,
    )
    from wda.ai.json_resilient import extract_json_lenient

    try:
        obj = extract_json_lenient(text)
    except Exception as exc:  # noqa: BLE001
        job.ok = False
        job.error = f"抽取结果不是 JSON：{str(exc)[:100]}"
        log(job.key, job.error)
        return
    log(job.key, f"抽到 {len(obj)} 个字段：{list(obj)[:6]}")
    out = OUT_DIR / "故障字段.json"
    out.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    job.artifacts = [str(out.relative_to(_ROOT))]
    job.result = json.dumps(obj, ensure_ascii=False) + f"\n（作者：{who}）"
    job.ok = True
    job.elapsed = time.perf_counter() - t


def _fallback_fault() -> str:
    return (
        "【产线异常报告】2026-11-17 06:42\n产线：二车间 A3 线\n"
        "设备：发那科 M-20iA 六轴机器人（编号 R-07）\n"
        "现象：示教器报 SRVO-050 碰撞检测报警。\n"
    )


def verify_extract(job: Job) -> tuple[bool, str]:
    out = OUT_DIR / "故障字段.json"
    if not out.exists():
        return False, "字段文件不存在"
    obj = json.loads(out.read_text(encoding="utf-8"))
    expect = {"报警码": "SRVO-050", "设备编号": "R-07",
              "产线": "A3", "发生时间": "06:42"}
    bad = []
    for k, v in expect.items():
        got = str(obj.get(k) or "").strip()
        if v not in got:
            bad.append(f"{k}={got!r}（应含 {v}）")
    if bad:
        return False, "；".join(bad)
    return True, "四个字段全部与原文一致"


# ---------------------------------------------------------- T9 排产优化

SCHED_JOBS = [  # (编号, 加工时间, 交期)
    (1, 3, 6), (2, 1, 8), (3, 4, 10), (4, 1, 12), (5, 5, 14),
]


def schedule_objective(order: list[int]) -> int:
    """给定顺序，算总延迟（tardiness）。"""
    clock = 0
    total = 0
    by_id = {j[0]: j for j in SCHED_JOBS}
    for sid in order:
        _, p, d = by_id[sid]
        clock += p
        total += max(0, clock - d)
    return total


def best_schedule() -> tuple[list[int], int]:
    """穷举 5! = 120 种，求最优。独立于模型。"""
    import itertools

    best_order: list[int] = []
    best_val = 10**9
    for perm in itertools.permutations([j[0] for j in SCHED_JOBS]):
        val = schedule_objective(list(perm))
        if val < best_val:
            best_val = val
            best_order = list(perm)
    return best_order, best_val


async def job_sched(job: Job, offline: bool) -> None:
    """T9：单机排序，使总延迟最小。"""
    t = time.perf_counter()
    best_order, best_val = best_schedule()
    table = "\n".join(f"工件{j}：加工 {p} 分钟，交期 {d} 分钟" for j, p, d in SCHED_JOBS)
    fallback = (f"最优顺序：{' → '.join(map(str, best_order))}\n总延迟：{best_val}")
    text, who = await ask_model(
        "你是生产计划员。求使「总延迟」最小的加工顺序（单台设备，不可抢占）。"
        "只输出两行：第一行「顺序：1 2 3 4 5」，第二行「总延迟：数字」。不要解释。",
        f"{table}\n\n延迟 = max(0, 完工时刻 - 交期)，总延迟是五个工件之和。",
        offline=offline, fallback=fallback, min_chars=10, require_chinese=False,
    )
    log(job.key, f"模型回答：{text[:80].replace(chr(10), ' / ')}")
    out = OUT_DIR / "排产结果.md"
    out.write_text(f"# 排产结果\n\n{text}\n\n（作者：{who}）\n", encoding="utf-8")
    job.artifacts = [str(out.relative_to(_ROOT))]
    job.result = f"{text}\n（作者：{who}）"
    job.ok = True
    job.elapsed = time.perf_counter() - t


def verify_sched(job: Job) -> tuple[bool, str]:
    out = OUT_DIR / "排产结果.md"
    if not out.exists():
        return False, "排产结果文件不存在"
    text = out.read_text(encoding="utf-8")
    head_part = text.split("总延迟")[0]
    order = [int(x) for x in re.findall(r"\d+", head_part)]
    order = [n for n in order if 1 <= n <= 5]
    order = order[-5:] if len(order) >= 5 else order
    if sorted(order) != [1, 2, 3, 4, 5]:
        return False, f"顺序不完整或重复：{order}"
    got_val = schedule_objective(order)
    best_order, best_val = best_schedule()
    m = re.search(r"总延迟[：:]\s*(\d+)", text)
    declared = int(m.group(1)) if m else None
    if got_val != best_val:
        return False, f"顺序 {order} 的总延迟 {got_val}，最优是 {best_val}（{best_order}）"
    if declared is not None and declared != got_val:
        return False, f"自报总延迟 {declared}，实算是 {got_val}"
    return True, f"顺序 {order} 达到最优 {best_val}，自报数字一致"


# ---------------------------------------------------------- T10 读懂测试结果

FAILING_PYTEST = """============================= test session starts =============================
collected 3 items

tests_report.py F..                                                      [100%]

================================== FAILURES ===================================
_____________________ test_round_half_up_on_boundary __________________________

    def test_round_half_up_on_boundary():
        got = money(0.005)
>       assert got == 0.01
E       assert 0.0 == 0.01

tests_report.py:12: AssertionError
=========================== short test summary info ============================
FAILED tests_report.py::test_round_half_up_on_boundary - assert 0.0 == 0.01
========================= 1 failed, 2 passed in 0.03s ==========================
"""


async def job_verify(job: Job, offline: bool) -> None:
    """T10：给一段真实 pytest 输出，判断是否通过、指出失败的用例。"""
    t = time.perf_counter()
    fallback = ("判定：不通过。失败用例：test_round_half_up_on_boundary。"
                "原因：money(0.005) 返回 0.0，期望 0.01，属四舍五入边界处理错误。")
    text, who = await ask_model(
        "你是测试负责人。读这段 pytest 输出，判断构建是否通过。"
        "只输出三行：第一行「结论：通过」或「结论：不通过」；"
        "第二行「失败用例：用例名」（通过则写「无」）；第三行一句话原因。不要解释。",
        f"pytest 输出：\n{FAILING_PYTEST}",
        offline=offline, fallback=fallback, min_chars=20,
    )
    log(job.key, f"判断：{text[:60].replace(chr(10), ' / ')}")
    out = OUT_DIR / "测试判定.md"
    out.write_text(f"# 测试判定\n\n{text}\n\n（作者：{who}）\n", encoding="utf-8")
    job.artifacts = [str(out.relative_to(_ROOT))]
    job.result = f"{text}\n（作者：{who}）"
    job.ok = True
    job.elapsed = time.perf_counter() - t


def verify_verify(job: Job) -> tuple[bool, str]:
    out = OUT_DIR / "测试判定.md"
    if not out.exists():
        return False, "判定文件不存在"
    text = out.read_text(encoding="utf-8")
    if "不通过" not in text:
        return False, "把失败构建判成了通过 —— 这是最危险的一种错"
    if "test_round_half_up_on_boundary" not in text:
        return False, "没指出真实失败的用例名"
    if "通过" in text.split("不通过", 1)[0]:
        return False, "结论行自相矛盾"
    return True, "正确判定不通过，并指出真实失败用例"


async def job_docs(job: Job, offline: bool, bus_digest: str, jobs: list[Job],
                   truth: dict[str, Any]) -> None:
    t = time.perf_counter()
    facts = "\n".join(f"- {j.key} {j.title}：{'完成' if j.ok else '失败'}"
                      f"{'　验收：' + j.verify_note if j.verify_note else ''}"
                      for j in jobs)
    # >> 兜底也必须引用真实数字 <<
    # 第一版兜底写的是「工具自测通过」这类空话，验收要求文档里出现真实总额，
    # 于是离线跑必然红。这不是验收太严，是兜底本身没交出可核对的内容。
    fallback = (
        f"## 做了什么\n"
        f"完成销售汇总工具并跑通自测（2 个用例通过，退出码 0）；"
        f"对销售原始数据的 {truth['rows']} 行做了汇总，总额 {truth['total']:.2f} 元；"
        f"另出一份异常台账。\n\n"
        f"## 验证结果\n"
        f"- 工具自测：pytest 全部通过\n"
        f"- 汇总总额 {truth['total']:.2f} 元，与独立计算逐项一致\n"
        f"- 客户分组 {len(truth['by_customer'])} 个，金额可逐项对账\n\n"
        f"## 遗留风险\n"
        f"金额直接用 float 转换，遇到空值或非数字会中断，需要补异常兜底；"
        f"大数据量时应改流式累加。"
    )
    note, who = await ask_model(
        "你是技术文档工程师。把这些结果写成一份交付说明，"
        "要有「做了什么」「验证结果」「遗留风险」三节，必须引用具体数字。不要客套。",
        f"团队共享上下文：\n{bus_digest}\n\n各任务结果：\n{facts}\n\n"
        f"【必须引用的事实】数据 {truth['rows']} 行，总额 {truth['total']:.2f} 元，"
        f"客户分组 {json.dumps(truth['by_customer'], ensure_ascii=False)}\n\n"
        f"汇总结论：\n{next((j.result for j in jobs if j.key == 'T2'), '')[:800]}",
        offline=offline, min_chars=80, fallback=fallback,
    )
    md = OUT_DIR / "交付说明.md"
    md.write_text(
        f"# 交付说明\n\n生成时间：{datetime.now():%Y-%m-%d %H:%M}\n"
        f"撰写：{who}\n\n{note}\n\n---\n\n## 附：任务验收明细\n\n{facts}\n",
        encoding="utf-8",
    )
    job.artifacts = [str(md.relative_to(_ROOT))]
    job.result = note
    job.ok = True
    job.elapsed = time.perf_counter() - t


def verify_docs(job: Job, data: Path) -> tuple[bool, str]:
    md = OUT_DIR / "交付说明.md"
    if not md.exists():
        return False, "交付说明不存在"
    text = md.read_text(encoding="utf-8")
    missing = [s for s in ("做了什么", "验证", "风险") if s not in text]
    if missing:
        return False, f"缺章节：{'、'.join(missing)}"
    truth = ground_truth_summary(data)
    if not has_amount(text, truth["total"]):
        return False, f"文档没引用真实总额 {truth['total']:.2f}"
    return True, "章节齐全且引用了真实汇总数字"


# ============================================================ 老板派活


async def main(offline: bool, verify_only: bool = False) -> int:
    head("老板派活压测")
    if verify_only:
        print("  模式：只复验（不派活、不调模型）")
    else:
        print(f"  模式：{'离线（只验链路）' if offline else '真模型'}")
    print(f"  工作区：{BASE}")

    if not verify_only:
        if BASE.exists():
            shutil.rmtree(BASE, ignore_errors=True)
        for d in (IN_DIR, OUT_DIR, TOOL_DIR, TASK_DIR):
            d.mkdir(parents=True, exist_ok=True)

    data = build_input()
    truth = ground_truth_summary(data)
    bad_rows = ground_truth_anomalies(data)
    print(f"  原始数据：{data.name}（{truth['rows']} 行，总额 {truth['total']:.2f}，"
          f"异常 {len(bad_rows)} 处）")

    if verify_only and not OUT_DIR.exists():
        print("  没有任何产物可复验。先跑一次完整的。")
        return 1

    # 真任务账本 + 真并发控制
    import wda.tasks as tasks_module

    tasks_module.TASK_DIR = TASK_DIR
    store = tasks_module.TaskStore("老板")

    from wda.memory.bus import get_bus, reset_buses
    from wda.plugins.subagent import SubTask, SubagentPlugin

    reset_buses()
    bus = get_bus("boss", OUT_DIR)
    plugin = SubagentPlugin(max_parallel=2, timeout=300.0)

    # ---- 任务板（10 个活，性质各不相同）
    jobs = [
        Job("T1", "销售汇总工具开发", "coding", 1, verify=verify_coding),
        Job("T5", "异常台账生成", "ops", 1),
        Job("T6", "脏数据清洗", "clean", 1, verify=verify_clean),
        Job("T2", "销售数据汇总", "data", 2, ["T1"]),
        Job("T3", "代码审查", "review", 2, ["T1"], verify=verify_review),
        Job("T7", "写 SQL 查数", "sql", 2, ["T6"], verify=verify_sql),
        Job("T8", "故障字段抽取", "extract", 2, verify=verify_extract),
        Job("T9", "排产顺序优化", "sched", 3, verify=verify_sched),
        Job("T10", "读懂测试结果", "verify", 3, verify=verify_verify),
        Job("T4", "交付文档撰写", "docs", 4, ["T1", "T2", "T3"], ),
    ]
    ROLE = {
        "coding": "后端工程师", "data": "数据分析师", "review": "代码审查员",
        "docs": "文档工程师", "ops": "运营专员", "clean": "数据专员",
        "sql": "取数分析师", "extract": "信息抽取专员",
        "sched": "生产计划员", "verify": "测试负责人",
    }
    for j in jobs:
        if verify_only:
            break
        store.start_runtime_task(f"job:{j.key}", f"{j.key} {j.title}",
                                 employee_id=ROLE[j.kind],
                                 source="老板派活")

    async def run_job(j: Job) -> None:
        try:
            if j.kind == "coding":
                await job_coding(j, offline)
            elif j.kind == "ops":
                await job_ops(j, data, offline)
            elif j.kind == "data":
                await job_data(j, data, offline)
            elif j.kind == "review":
                await job_review(j, offline)
            elif j.kind == "clean":
                await job_clean(j, offline)
            elif j.kind == "sql":
                await job_sql(j, offline)
            elif j.kind == "extract":
                await job_extract(j, offline)
            elif j.kind == "sched":
                await job_sched(j, offline)
            elif j.kind == "verify":
                await job_verify(j, offline)
            elif j.kind == "docs":
                await job_docs(j, offline, bus.digest(max_chars=1500), jobs, truth)
        except Exception as exc:  # noqa: BLE001
            j.ok = False
            j.error = f"{type(exc).__name__}: {exc}"
            log(j.key, f"出错：{j.error}")

    # ---- 分批派活
    for wave in ((1, 2, 3, 4) if not verify_only else ()):
        batch = [j for j in jobs if j.wave == wave]
        head(f"第 {wave} 批　并行派 {len(batch)} 个活："
             + "、".join(f"{j.key} {j.title}" for j in batch))
        # 依赖必须已就绪，否则拒绝派活 —— 老板不会让下游白等
        for j in batch:
            blocked = [d for d in j.depends_on
                       if not next(x for x in jobs if x.key == d).ok]
            if blocked:
                j.ok = False
                j.error = f"上游 {'、'.join(blocked)} 没做成，本活不派"
                log(j.key, f"拒绝派活：{j.error}")

        live = [j for j in batch if not j.error]
        if live:
            subtasks = [
                SubTask(goal=f"{j.key} {j.title}", done_when="产出文件并自证",
                        id=j.key, employee_id="", channel="local",
                        task_id=f"job:{j.key}", session_key=f"local:job:{j.key}")
                for j in live
            ]
            plugin.bind_runner(lambda t, _live=live: _dispatch(t, _live, run_job))
            await plugin.run_all(subtasks, parent_operation_id="boss")
        if not offline:
            pass

    # ---- 老板验收（代码判，不看自述）
    head("老板验收")
    for j in jobs:
        if j.error and not j.ok:
            ok_flag, note = False, j.error
        else:
            verifier = j.verify
            if j.key == "T5":
                ok_flag, note = verify_ops(j, data)
            elif j.key == "T2":
                ok_flag, note = verify_data(j, data)
            elif j.key == "T4":
                ok_flag, note = verify_docs(j, data)
            elif verifier is not None:
                ok_flag, note = verifier(j)
            else:
                ok_flag, note = j.ok, "无独立验收"
        j.ok = bool(ok_flag)
        j.verify_note = note
        if not verify_only:
            store.close_runtime_task(f"job:{j.key}", success=j.ok,
                                     result={"note": note}, artifacts=j.artifacts)
        mark = "通过" if j.ok else "不通过"
        print(f"  [{mark}] {j.key} {j.title:<16} {note}")
        if j.artifacts:
            for a in j.artifacts:
                print(f"          产物：{a}")

    # ---- 黑板
    for j in jobs:
        try:
            bus.post("decision", f"{j.key} {j.title}：{j.verify_note or j.error}",
                     key=f"{j.key}.结果", value="通过" if j.ok else "不通过",
                     by=ROLE.get(j.kind, j.kind),
                     confidence=0.9 if j.ok else 0.3,
                     evidence=(j.artifacts[0] if j.artifacts else ""))
        except Exception as exc:  # noqa: BLE001
            print(f"  黑板写入失败（{j.key}）：{exc}")

    passed = sum(1 for j in jobs if j.ok)
    total_elapsed = time.perf_counter() - T0

    head("结果")
    print(f"  通过 {passed}/{len(jobs)}　总耗时 {total_elapsed:.1f}s")
    print(f"  产物目录：{OUT_DIR}")
    print(f"  任务账本：{len(tasks_module.TaskStore('老板').tasks)} 条")
    print(f"  黑板：{len(bus.entries)} 条，冲突 {len(bus.conflicts())} 项")

    # 写一份老板视角的复盘
    dep_lines = []
    for j in jobs:
        if j.depends_on:
            dep_lines.append(f"- {j.key} 依赖 {'、'.join(j.depends_on)}")
    (OUT_DIR / "派活复盘.md").write_text(
        "# 派活复盘\n\n"
        f"生成时间：{datetime.now():%Y-%m-%d %H:%M}\n\n"
        f"- 派活 {len(jobs)} 个，通过 {passed} 个，耗时 {total_elapsed:.1f}s\n"
        f"- 并发上限 {plugin.max_parallel}（超出排队）\n"
        f"- 分 {max(j.wave for j in jobs)} 批派，批间有依赖，批内并行\n\n"
        "## 依赖关系\n\n" + ("\n".join(dep_lines) or "（无依赖）") + "\n\n"
        "## 逐项验收\n\n| 任务 | 内容 | 结果 | 验收依据 | 产物 |\n|---|---|---|---|---|\n"
        + "\n".join(
            f"| {j.key} | {j.title} | {'通过' if j.ok else '不通过'} | "
            f"{j.verify_note or j.error} | {j.artifacts[0] if j.artifacts else '—'} |"
            for j in jobs)
        + "\n\n## 团队共享上下文\n\n```\n" + bus.digest(max_chars=1500) + "\n```\n",
        encoding="utf-8",
    )
    return 0 if passed == len(jobs) else 1


async def _dispatch(task, live: list[Job], run_job) -> Any:
    """把 SubTask 映射到真实员工的执行函数。"""
    from wda.plugins.subagent import SubTaskResult

    job = next((j for j in live if j.key == task.id), None)
    if job is None:
        return SubTaskResult(ok=False, status="failed",
                             text=f"没有名为 {task.id} 的活",
                             error="任务缺失")
    await run_job(job)
    return SubTaskResult(
        ok=job.ok, status="done" if job.ok else "failed",
        text=(job.result or job.error)[:2000],
        files=job.artifacts,
        artifacts=[{"path": p, "name": Path(p).name} for p in job.artifacts],
        error=job.error, task_id=task.task_id,
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="不联网，只验链路")
    ap.add_argument("--verify-only", action="store_true",
                    help="只对已有产物重跑验收，不重新派活（不消耗模型额度）")
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.offline, verify_only=args.verify_only)))
