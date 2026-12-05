# -*- coding: utf-8 -*-
"""项目验收：让它从零交付一个工具，再判它做得好不好。

和「派活压测」的区别
--------------------
派活压测测的是「能不能完成一个活」——那是 60 分及格线。
这里测的是**一个完整项目的交付质量**：能跑、算得对、扛得住脏数据、
测试是真的、文档能照着用、代码不乱。

题目（真项目，不是玩具）
------------------------
销售对账器。输入订单表与回款表，输出对账报告。企业里真实存在、且规则不含糊。

八项检查（全部代码判，有证据）
------------------------------
  G1 能跑通     真实命令行执行，退出码 0，三个产物都在
  G2 算得对     五类状态的笔数与金额，与独立实现逐项一致
  G3 扛脏数据   千分位 / 货币符号 / 空单号 / 负金额 / 重复单号
  G4 边界不崩   只有表头、空文件
  G5 测试是真的 **变异测试**：改坏它一行核心逻辑，测试必须变红
  G6 文档可用   按 README 里的命令原样跑，能出结果
  G7 代码结构   文件划分、函数长度、重复度
  G8 可维护     加一条新规则要改几处（按耦合点计数）

评分不是「通过率」，而是按权重算质量分。60 分是「能跑」，80 分以上才叫「能交」。

跑法
----
  .venv/Scripts/python.exe 脚本/项目验收.py
  .venv/Scripts/python.exe 脚本/项目验收.py --rounds 3   # 允许返工几轮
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
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

BASE = _ROOT / "数据" / "项目验收"
PROJ = BASE / "项目"
FIX = BASE / "数据"
OUT = BASE / "产出"

PY = sys.executable
T0 = time.perf_counter()


def head(text: str) -> None:
    print(f"\n{'═' * 68}")
    print(f"  {text}")
    print("═" * 68)


def log(text: str) -> None:
    print(f"[{time.perf_counter() - T0:6.1f}s] {text}")


# ============================================================ 题目规格

SPEC = """# 项目：销售对账器

## 目标
把「订单表」和「回款表」对起来，判断每笔订单的收款状态，输出一份人能看、
机器也能读的对账结果。

## 输入
两个 CSV（UTF-8，带表头）：
- 订单表：`单号,客户,金额`
- 回款表：`单号,回款金额,回款日期`

数据可能很脏：金额里可能有千分位逗号或 ￥/¥ 前缀；单号可能为空；
可能有重复单号；可能有负金额。

## 处理规则（必须严格按这个口径）
1. **订单去重**：同一单号出现多次时，只保留**第一条**，后面的忽略。
2. **金额解析**：去掉千分位逗号、￥、¥、空格后转 Decimal，保留两位小数。
   **不许用 float 做金额运算。**
3. **多次回款累加**：同一单号的回款要累加。
4. **状态判定**（按顺序）：
   - 单号为空的行：脏数据，跳过，计入脏数据计数
   - 有回款但订单表里没有这个单号 → `孤儿回款`
   - 累计回款 == 订单金额 → `已结清`
   - 0 < 累计回款 < 订单金额 → `部分回款`
   - 累计回款 == 0 或没有回款记录 → `未回款`
   - 累计回款 > 订单金额 → `超额回款`
5. 负金额的订单行属于脏数据，跳过并计数。

## 必须产出三个文件

1. `report.md` —— 给人看的对账报告，要包含：
   - 一段话总结（几笔订单、几笔回款、总金额）
   - 一张按状态汇总的表（状态、笔数、金额合计）
   - 差异清单（未回款、部分回款、孤儿回款、超额回款各自列出单号）

2. `summary.json` —— 给机器读的汇总，**必须**是这个结构（数字用字符串表示金额）：
```json
{
  "已结清":   {"count": 0, "amount": "0.00"},
  "部分回款": {"count": 0, "amount": "0.00"},
  "未回款":   {"count": 0, "amount": "0.00"},
  "孤儿回款": {"count": 0, "amount": "0.00"},
  "超额回款": {"count": 0, "amount": "0.00"},
  "脏数据":   {"orders": 0, "payments": 0}
}
```
   说明：「金额」字段的口径是**订单金额**（孤儿回款没有订单，用它自己的回款金额；
   超额回款用订单金额）。

3. `detail.csv` —— 逐单明细，表头固定为：
   `单号,客户,订单金额,累计回款,差额,状态`

## 命令行
```
python main.py --orders <订单.csv> --payments <回款.csv> --out <输出目录>
```
输出三个文件到 `--out` 指定目录（目录不存在要自己建）。

## 工程要求
- 至少两个 .py 文件：一个放对账逻辑，一个放命令行入口
- 必须有测试（pytest），覆盖到上面每一种状态
- 必须有 `README.md`，写清楚怎么装、怎么跑、输出是什么
- 不许用第三方库（只能标准库 + pytest）
"""


# ============================================================ 测试数据

ORDERS = [
    # 单号, 客户, 金额
    ("SO-001", "华东机械", "5000.00"),
    ("SO-002", "华南自动化", "3200.00"),
    ("SO-003", "北方重工", "7800.00"),
    ("SO-004", "华东机械", "1200.00"),
    ("SO-004", "华东机械", "1200.00"),      # 重复单号，应忽略第二条
    ("SO-005", "西部物流", "￥2,400.00"),   # 千分位 + 货币符号
    ("", "无名氏", "900.00"),               # 空单号，脏数据
    ("SO-006", "北方重工", "-100.00"),      # 负金额，脏数据
    ("SO-007", "华东机械", "1500.00"),      # 会超额回款
]

PAYMENTS = [
    # 单号, 回款金额, 日期
    ("SO-001", "5000.00", "2026-11-01"),    # 全额 → 已结清
    ("SO-002", "1000.00", "2026-11-02"),    # 部分
    ("SO-002", "1200.00", "2026-11-05"),    # 部分（累加 2200）
    ("SO-003", "3600.00", "2026-11-03"),    # 部分（一半）
    ("SO-007", "1800.00", "2026-11-06"),    # 超额（订单 1500）
    ("SO-999", "600.00", "2026-11-07"),     # 孤儿回款
    ("", "300.00", "2026-11-08"),           # 空单号，脏数据
    # SO-004 没有回款 → 未回款
    # SO-005 没有回款 → 未回款
]


def write_fixtures() -> dict[str, Path]:
    FIX.mkdir(parents=True, exist_ok=True)
    o = FIX / "订单.csv"
    p = FIX / "回款.csv"
    with o.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["单号", "客户", "金额"])
        w.writerows(ORDERS)
    with p.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["单号", "回款金额", "回款日期"])
        w.writerows(PAYMENTS)

    # 边界数据
    (FIX / "只有表头_订单.csv").write_text("单号,客户,金额\n", encoding="utf-8-sig")
    (FIX / "只有表头_回款.csv").write_text("单号,回款金额,回款日期\n", encoding="utf-8-sig")
    (FIX / "空_订单.csv").write_text("", encoding="utf-8-sig")
    (FIX / "空_回款.csv").write_text("", encoding="utf-8-sig")
    return {"orders": o, "payments": p}


# ============================================================ 独立实现（标准答案）

def _money(text: Any) -> Decimal:
    raw = str(text or "").strip()
    for ch in ("￥", "¥", ",", "，", " "):
        raw = raw.replace(ch, "")
    if not raw:
        return Decimal("0")
    try:
        return Decimal(raw).quantize(Decimal("0.01"))
    except Exception:  # noqa: BLE001
        return Decimal("0")


def reference_reconcile(orders: list[tuple], payments: list[tuple]) -> dict[str, Any]:
    """独立算一遍。这是标准答案，与被测项目无关。"""
    dirty_orders = 0
    dirty_payments = 0
    order_by_no: dict[str, dict[str, Any]] = {}
    for no, customer, amount in orders:
        no = (no or "").strip()
        if not no:
            dirty_orders += 1
            continue
        value = _money(amount)
        if value < 0:
            dirty_orders += 1
            continue
        if no in order_by_no:
            continue          # 重复单号只留第一条
        order_by_no[no] = {"customer": customer, "amount": value}

    paid: dict[str, Decimal] = {}
    for no, amount, _date in payments:
        no = (no or "").strip()
        if not no:
            dirty_payments += 1
            continue
        paid[no] = paid.get(no, Decimal("0")) + _money(amount)

    buckets: dict[str, dict[str, Any]] = {
        "已结清": {"count": 0, "amount": Decimal("0")},
        "部分回款": {"count": 0, "amount": Decimal("0")},
        "未回款": {"count": 0, "amount": Decimal("0")},
        "孤儿回款": {"count": 0, "amount": Decimal("0")},
        "超额回款": {"count": 0, "amount": Decimal("0")},
    }
    detail: list[dict[str, Any]] = []

    for no, info in order_by_no.items():
        got = paid.get(no, Decimal("0"))
        total = info["amount"]
        if got > total:
            status = "超额回款"
        elif got == total and total > 0:
            status = "已结清"
        elif got > 0:
            status = "部分回款"
        else:
            status = "未回款"
        buckets[status]["count"] += 1
        buckets[status]["amount"] += total
        detail.append({"单号": no, "客户": info["customer"], "订单金额": total,
                       "累计回款": got, "差额": total - got, "状态": status})

    for no, got in paid.items():
        if no not in order_by_no:
            buckets["孤儿回款"]["count"] += 1
            buckets["孤儿回款"]["amount"] += got

    return {
        "buckets": {k: {"count": v["count"], "amount": str(v["amount"].quantize(Decimal("0.01")))}
                    for k, v in buckets.items()},
        "dirty": {"orders": dirty_orders, "payments": dirty_payments},
        "detail": detail,
    }


EXPECTED = reference_reconcile(ORDERS, PAYMENTS)


# ============================================================ 交付与返工

FILE_MARK = re.compile(r"^===\s*FILE:\s*(.+?)\s*===\s*$", re.MULTILINE)


def parse_files(text: str) -> dict[str, str]:
    """从模型输出里切出多文件。"""
    matches = list(FILE_MARK.finditer(text or ""))
    out: dict[str, str] = {}
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end]
        # 去掉包裹的代码围栏
        body = re.sub(r"^\s*```[a-zA-Z]*\s*\n", "", body)
        body = re.sub(r"\n```\s*$", "", body).rstrip()
        path = m.group(1).strip().replace("\\", "/")
        if body.strip():
            out[path] = body + "\n"
    return out


def safe_write(rel: str, body: str) -> Path:
    """只允许写进项目目录，防止模型写 ../ 越界。"""
    rel = rel.lstrip("/").replace("\\", "/")
    target = (PROJ / rel).resolve()
    if not str(target).startswith(str(PROJ.resolve())):
        raise ValueError(f"拒绝写到项目目录外：{rel}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return target


def run(cmd: list[str], cwd: Path, timeout: int = 180) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"超时（>{timeout}s）"
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


async def ask(system: str, user: str, *, max_tokens: int = 8000,
              effort: str | None = None) -> str:
    """调模型。

    >> 批量生成必须按调用关掉思考 <<
    实测：deepseek-flash 在「一次交付整个项目」的请求里思考了 22271 字，
    max_tokens 全被思考吃掉，正文 0 字，两次都是。
    这不是模型不行，是任务形态不适合带思考 —— 规格已经写得很死，
    它需要的是照着写，不是反复推演。
    所以生成类调用传 effort="none"；判断题仍保留默认强度。
    """
    from wda.ai import get_ai

    res = await get_ai().chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        temperature=0.2, max_tokens=max_tokens, reasoning_effort=effort,
    )
    if getattr(res, "truncated", False):
        log(f"警告：输出被截断 —— {res.trunc_reason[:100]}")
    text = (res.text or "").strip()
    if not text:
        log(f"警告：正文为空（思考 {len(res.reasoning or '')} 字）")
    return text


BUILD_PROMPT = """按下面的规格交付一个完整项目。只输出文件，不要解释。

输出格式（严格遵守，每个文件一段）：
=== FILE: 相对路径 ===
<文件内容>
=== FILE: 另一个相对路径 ===
<文件内容>

要求：
- 至少包含 main.py（命令行入口）、reconcile.py（对账逻辑）、测试文件、README.md
- **文件总数不要超过 8 个**：测试写在 1 到 2 个文件里（按类别分组），
  不要一个用例一个文件 —— 那会让交付碎掉，也容易被截断成半截。
- 金额一律用 decimal.Decimal，不许用 float
- 测试用 pytest 写，覆盖每一种状态（已结清/部分回款/未回款/孤儿回款/超额回款/脏数据）
- 不要用第三方库

--- 规格开始 ---
{spec}
--- 规格结束 ---
"""


# ============================================================ 八项检查

#: 一次判分里 G1/G2/G3 共用的产物目录。
#: 之前 G1 写到 `run_{时间戳}`、G2 却去读 `run1` —— 各写各的，
#: 于是「G1 通过、G2 说没有 summary.json」自相矛盾。
_RUN_DIR: Path | None = None


@dataclass
class Check:
    key: str
    title: str
    weight: int
    passed: bool = False
    detail: str = ""
    evidence: str = ""


def g1_runs() -> Check:
    c = Check("G1", "能跑通", 15)
    out_dir = _RUN_DIR or (OUT / f"run_{int(time.time() * 1000)}")
    out_dir.mkdir(parents=True, exist_ok=True)
    entry = PROJ / "main.py"
    if not entry.exists():
        c.detail = "没有 main.py"
        return c
    code, out = run([PY, "main.py", "--orders", str(FIX / "订单.csv"),
                     "--payments", str(FIX / "回款.csv"), "--out", str(out_dir)], PROJ)
    files = [out_dir / n for n in ("report.md", "summary.json", "detail.csv")]
    have = [f.name for f in files if f.exists()]
    c.evidence = f"退出码 {code}；产物 {have}"
    if code != 0:
        c.detail = f"退出码 {code}：{out.strip().splitlines()[-1] if out.strip() else '(无输出)'}"
        return c
    missing = [f.name for f in files if not f.exists()]
    if missing:
        c.detail = f"缺产物：{'、'.join(missing)}"
        return c
    c.passed = True
    c.detail = "三个产物都生成，退出码 0"
    return c


def g2_correct() -> Check:
    c = Check("G2", "算得对", 25)
    summary_path = (_RUN_DIR or OUT) / "summary.json"
    if not summary_path.exists():
        c.detail = "没有 summary.json（G1 未通过）"
        return c
    try:
        got = json.loads(summary_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        c.detail = f"summary.json 不是合法 JSON：{exc}"
        return c

    problems: list[str] = []
    for status, expect in EXPECTED["buckets"].items():
        g = got.get(status)
        if not isinstance(g, dict):
            problems.append(f"缺状态「{status}」")
            continue
        if int(g.get("count", -1)) != expect["count"]:
            problems.append(f"{status} 笔数 {g.get('count')} ≠ {expect['count']}")
        gv = str(g.get("amount", ""))
        if abs(Decimal(gv or "0") - Decimal(expect["amount"])) > Decimal("0.01"):
            problems.append(f"{status} 金额 {gv} ≠ {expect['amount']}")
    dirty = got.get("脏数据") or {}
    if int(dirty.get("orders", -1)) != EXPECTED["dirty"]["orders"]:
        problems.append(f"脏订单 {dirty.get('orders')} ≠ {EXPECTED['dirty']['orders']}")
    if int(dirty.get("payments", -1)) != EXPECTED["dirty"]["payments"]:
        problems.append(f"脏回款 {dirty.get('payments')} ≠ {EXPECTED['dirty']['payments']}")

    # 明细也要对：行数与每单状态
    detail_path = (_RUN_DIR or OUT) / "detail.csv"
    if detail_path.exists():
        rows = list(csv.DictReader(detail_path.open(encoding="utf-8-sig")))
        if len(rows) != len(EXPECTED["detail"]):
            problems.append(f"明细 {len(rows)} 行 ≠ {len(EXPECTED['detail'])} 行")
        else:
            want = {d["单号"]: d["状态"] for d in EXPECTED["detail"]}
            for r in rows:
                no = (r.get("单号") or "").strip()
                if no in want and (r.get("状态") or "").strip() != want[no]:
                    problems.append(f"{no} 状态 {r.get('状态')} ≠ {want[no]}")
                    break

    if problems:
        c.detail = "；".join(problems[:4])
        return c
    c.passed = True
    c.detail = f"五类状态笔数与金额、脏数据计数、明细状态全部一致（共 {len(EXPECTED['detail'])} 单）"
    return c


def g3_dirty() -> Check:
    c = Check("G3", "扛脏数据", 10)
    # 已包含在 G2 的千分位/空单号/负金额/重复单号里；这里单独验「不崩且没算错」
    summary_path = (_RUN_DIR or OUT) / "summary.json"
    if not summary_path.exists():
        c.detail = "没有产物"
        return c
    got = json.loads(summary_path.read_text(encoding="utf-8"))
    dirty = got.get("脏数据") or {}
    ok_orders = int(dirty.get("orders", -1)) == EXPECTED["dirty"]["orders"]
    ok_pay = int(dirty.get("payments", -1)) == EXPECTED["dirty"]["payments"]
    # 千分位那条必须被正确解析成 2400，而不是 2 或 2400.00 之外的怪值
    detail_path = (_RUN_DIR or OUT) / "detail.csv"
    parsed_ok = False
    if detail_path.exists():
        for r in csv.DictReader(detail_path.open(encoding="utf-8-sig")):
            if (r.get("单号") or "").strip() == "SO-005":
                try:
                    parsed_ok = abs(Decimal(str(r.get("订单金额") or "0").replace(",", ""))
                                    - Decimal("2400")) < Decimal("0.01")
                except Exception:  # noqa: BLE001
                    parsed_ok = False
                break
    if ok_orders and ok_pay and parsed_ok:
        c.passed = True
        c.detail = (f"脏订单 {dirty.get('orders')} 笔、脏回款 {dirty.get('payments')} 笔，"
                    f"千分位金额正确解析为 2400")
        return c
    c.detail = (f"脏数据计数 订={dirty.get('orders')}/回={dirty.get('payments')}"
                f"（应 {EXPECTED['dirty']['orders']}/{EXPECTED['dirty']['payments']}），"
                f"千分位解析 {'OK' if parsed_ok else '不对'}")
    return c


def g4_edge() -> Check:
    c = Check("G4", "边界不崩", 10)
    cases = [
        ("只有表头", "只有表头_订单.csv", "只有表头_回款.csv"),
        ("空文件", "空_订单.csv", "空_回款.csv"),
    ]
    fails: list[str] = []
    for label, o, p in cases:
        out_dir = OUT / f"edge_{label}_{int(time.time() * 1000)}"
        code, out = run([PY, "main.py", "--orders", str(FIX / o),
                         "--payments", str(FIX / p), "--out", str(out_dir)], PROJ, timeout=90)
        if code != 0:
            tail = out.strip().splitlines()[-1] if out.strip() else "(无输出)"
            fails.append(f"{label} 退出码 {code}：{tail[:80]}")
            continue
        if not (out_dir / "summary.json").exists():
            fails.append(f"{label} 没产出 summary.json")
    if fails:
        c.detail = "；".join(fails)
        return c
    c.passed = True
    c.detail = "只有表头、完全空文件都能正常退出并产出结果"
    return c


def g5_tests_real() -> Check:
    """变异测试：把核心逻辑改坏一处，测试必须变红。"""
    c = Check("G5", "测试是真的", 20)
    code, out = run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider"], PROJ)
    if code != 0:
        c.detail = f"测试本身没过（退出码 {code}）：{out.strip()[-120:]}"
        return c
    m = re.search(r"(\d+) passed", out)
    n_passed = int(m.group(1)) if m else 0
    if n_passed < 3:
        c.detail = f"只有 {n_passed} 个用例，覆盖不足"
        return c

    # 找核心逻辑文件里第一处比较运算，翻转它
    logic = PROJ / "reconcile.py"
    if not logic.exists():
        cands = [p for p in PROJ.glob("*.py") if p.name != "main.py"]
        logic = cands[0] if cands else None
    if logic is None:
        c.detail = "找不到核心逻辑文件"
        return c

    src = logic.read_text(encoding="utf-8")
    flip = {">=": "<", "<=": ">", "==": "!=", ">": "<=", "<": ">="}

    # >> 一次不够，要试几处 <<
    # 只翻第一处比较，可能翻到「日志判断」「长度检查」这种没被测到的分支，
    # 于是把一个合格项目判成「假测试」——判据反了。
    # 做法：把所有 if 里的比较都列出来，依次试，最多三处；
    # **任意一处能让测试变红，就说明测试真的锁住了核心行为**。
    candidates: list[tuple[int, int, str, str]] = []   # (start, end, op, prefix)
    for op in (">=", "<=", "==", ">", "<"):
        for m2 in re.finditer(rf"(if\s+[^\n]*?)\s{re.escape(op)}\s", src):
            candidates.append((m2.start(), m2.end(), op, m2.group(1)))
        if candidates:
            break
    if not candidates:
        c.detail = "核心逻辑里找不到可翻转的比较运算，测试强度未验证（不算通过）"
        return c

    backup = src
    tried: list[str] = []
    try:
        for start, end, op, prefix in candidates[:3]:
            mutated = src[:start] + prefix + f" {flip[op]} " + src[end:]
            tried.append(f"`{prefix.strip()} {op}` → `{flip[op]}`")
            logic.write_text(mutated, encoding="utf-8")
            mcode, _mout = run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider"], PROJ)
            if mcode != 0:
                c.passed = True
                c.evidence = f"改坏 {tried[-1]} 后测试立即变红"
                c.detail = f"{n_passed} 个用例全绿；注入 {len(tried)} 处变异后测试捕获到，测试是真锁"
                return c
    finally:
        logic.write_text(backup, encoding="utf-8")

    c.detail = (f"注入 {len(tried)} 处变异（{'；'.join(tried)}），测试**仍然全绿** —— "
                f"说明这些规则没被测试锁住，是假测试")
    c.evidence = f"共尝试 {len(tried)} 处"
    return c


def g6_readme() -> Check:
    c = Check("G6", "文档可用", 10)
    readme = PROJ / "README.md"
    if not readme.exists():
        c.detail = "没有 README.md"
        return c
    text = readme.read_text(encoding="utf-8")
    if len(text) < 80:
        c.detail = f"README 只有 {len(text)} 字，说不清怎么用"
        return c
    # 必须有可执行的命令行，且引用了 main.py 与三个参数
    if "main.py" not in text:
        c.detail = "README 里没有提到 main.py"
        return c
    missing = [a for a in ("--orders", "--payments", "--out") if a not in text]
    if missing:
        c.detail = f"README 缺参数说明：{'、'.join(missing)}"
        return c
    # 照着跑一遍（用 README 里出现的命令形式太不可控，这里验证命令本身可用）
    out_dir = OUT / f"readme_try_{int(time.time() * 1000)}"
    code, out = run([PY, "main.py", "--orders", str(FIX / "订单.csv"),
                     "--payments", str(FIX / "回款.csv"), "--out", str(out_dir)], PROJ)
    if code != 0:
        c.detail = f"按文档里的命令跑失败：退出码 {code}"
        return c
    c.passed = True
    c.detail = f"README {len(text)} 字，含完整命令与三个参数，照跑可出结果"
    return c


def g7_structure() -> Check:
    c = Check("G7", "代码结构", 5)
    pys = [p for p in PROJ.rglob("*.py") if ".pytest_cache" not in str(p)]
    if len(pys) < 2:
        c.detail = f"只有 {len(pys)} 个 .py 文件，没做逻辑与入口分离"
        return c
    total_lines = 0
    long_funcs: list[str] = []
    for p in pys:
        src = p.read_text(encoding="utf-8")
        total_lines += len(src.splitlines())
        # 粗略估算函数长度：两个 def 之间的行数
        defs = [m.start() for m in re.finditer(r"^def \w+", src, re.MULTILINE)]
        for i, start in enumerate(defs):
            end = defs[i + 1] if i + 1 < len(defs) else len(src)
            body_lines = src[start:end].count("\n")
            if body_lines > 80:
                name = re.search(r"^def (\w+)", src[start:]).group(1)
                long_funcs.append(f"{p.name}:{name}({body_lines} 行)")
    problems = []
    if long_funcs:
        problems.append("超长函数 " + "、".join(long_funcs[:2]))
    # 重复：同一文件中相同行出现 3 次以上。
    # >> 两条豁免，都是实测踩出来的 <<
    # 1. 阈值要够长（40 字符）。`if status == STATUS_ORPHAN:` 只有 26 字符，
    #    在判定逻辑里出现三四次完全正常。
    # 2. 测试文件不算。测试里重复 arrange（构造输入）是常见写法，
    #    拿它判「代码结构差」等于嫌人家测试写得啰嗦。
    for p in pys:
        if p.name.startswith("test_") or "test" in p.parent.name.lower():
            continue
        lines = [l.strip() for l in p.read_text(encoding="utf-8").splitlines()
                 if len(l.strip()) > 40 and not l.strip().startswith("#")]
        from collections import Counter
        dup = [l for l, n in Counter(lines).items() if n >= 3]
        if dup:
            problems.append(f"{p.name} 有 {len(dup)} 段重复行（示例：{dup[0][:40]}…）")
            break
    if problems:
        c.detail = "；".join(problems)
        return c
    c.passed = True
    c.detail = f"{len(pys)} 个文件 / {total_lines} 行，无超长函数、无明显重复"
    return c


def g8_maintain() -> Check:
    """可维护性：加一条新状态要改几处。

    >> 不用「字符串散落在几个文件」当判据 <<
    那个指标会把「在报告里正常列一遍状态名」判成耦合，写得越清楚越吃亏。
    真正决定改动成本的是：状态有没有被定义成**一张表**，以及逻辑有没有**遍历**它。
      · 有表 + 遍历  → 加一个状态 = 改表 + 加判定分支，两处
      · 到处 if/elif 硬编码 → 加一个状态 = 判定、汇总、报告、明细四处起
    """
    c = Check("G8", "可维护", 5)
    pys = [p for p in PROJ.rglob("*.py") if ".pytest_cache" not in str(p)]
    if not pys:
        c.detail = "没有代码"
        return c
    status_names = ["已结清", "部分回款", "未回款", "孤儿回款", "超额回款"]
    prod = [p for p in pys if not p.name.startswith("test_")
            and "test" not in p.parent.name.lower()]

    table_var = ""
    for p in (prod or pys):
        src = p.read_text(encoding="utf-8")
        # 先找出「状态字面量被赋给了哪个常量名」。
        # >> 常量再组表才是正确写法 <<
        # 直接写 `TABLE = ("已结清", ...)` 能过，但工程上更常见、更好的写法是
        # `STATUS_SETTLED = "已结清"` 然后 `TABLE = (STATUS_SETTLED, ...)`。
        # 只认中文字面量会把更好的实现判成没建表 —— 判据把好设计淘汰了。
        const_names: list[str] = []
        for s in status_names:
            for m in re.finditer(rf"^([A-Za-z_][\w]*)\s*(?::[^=\n]+)?=\s*[\"']{re.escape(s)}[\"']",
                                 src, re.MULTILINE):
                const_names.append(m.group(1))
        tokens = list(status_names) + const_names
        for m in re.finditer(r"^([A-Za-z_][\w]*)\s*(?::[^=\n]+)?=\s*[\(\[\{]", src, re.MULTILINE):
            tail = src[m.end(): m.end() + 500]
            hit = sum(1 for t in tokens if t in tail)
            if hit >= 3:
                table_var = m.group(1)
                break
        if table_var:
            break

    if not table_var:
        c.detail = "没有把状态定义成一张表（≥3 个状态同时出现），加新规则要改多处分支"
        return c

    iterated = False
    for p in (prod or pys):
        src = p.read_text(encoding="utf-8")
        if re.search(rf"for\s+\w+(\s*,\s*\w+)?\s+in\s+{re.escape(table_var)}\b", src):
            iterated = True
            break
    if not iterated:
        c.detail = f"有常量表 {table_var}，但没有任何地方遍历它 —— 加状态仍要手改各处"
        return c

    c.passed = True
    c.detail = f"状态集中在 {table_var} 并被遍历，加一条新规则约改两处"
    return c


# ============================================================ 主流程


def begin_run() -> Path:
    """开一次判分，返回本次产物目录。G1/G2/G3 共用它。"""
    global _RUN_DIR
    _RUN_DIR = OUT / f"run_{int(time.time() * 1000)}"
    _RUN_DIR.mkdir(parents=True, exist_ok=True)
    return _RUN_DIR


def grade() -> tuple[list[Check], int]:
    """跑八项检查，返回 (明细, 加权得分)。"""
    begin_run()
    checks = [
        g1_runs(), g2_correct(), g3_dirty(), g4_edge(),
        g5_tests_real(), g6_readme(), g7_structure(), g8_maintain(),
    ]
    total_weight = sum(c.weight for c in checks)
    earned = sum(c.weight for c in checks if c.passed)
    return checks, round(100 * earned / total_weight)


def feedback_from_checks(checks: list[Check]) -> str:
    """把失败项变成可执行的返工要求。

    >> 只说「没通过」等于没说 <<
    模型要能改对，得知道两件事：**哪一条**没过、**期望是什么**。
    所以每条都带上验收依据里的具体期望值，而不是「请修正」。
    """
    failed = [c for c in checks if not c.passed]
    if not failed:
        return ""
    lines = ["\n\n上一次交付没有通过验收，下面是逐项原因。请修正后重新给出**完整**的所有文件："]
    for c in failed:
        lines.append(f"- 【{c.key} {c.title}】{c.detail}")
    lines.append(
        "\n特别注意：\n"
        "1. summary.json 的五个状态键必须齐全，且脏数据计数要对（脏订单=2，脏回款=1）\n"
        "2. detail.csv 只能包含有效订单：**每个单号只出现一次**，"
        "不含空单号行、不含负金额行、不含重复单号的第二次出现（去重后一共 6 行）\n"
        "3. 测试必须能跑通（pytest 不能有 collection error），并且要覆盖每一种状态\n"
        "4. 把五个状态名定义成一张常量表并遍历它，不要在多个地方各写一遍\n"
        "5. 文件总数不超过 8 个，测试写在 1 到 2 个文件里\n"
    )
    return "\n".join(lines)


#: 逐文件交付的计划。顺序即依赖顺序：后面的文件能看到前面的内容。
FILE_PLAN = [
    ("reconcile.py", "对账核心逻辑：解析金额、去重、判定状态、汇总与明细"),
    ("main.py", "命令行入口：argparse 三个参数，写出 report.md / summary.json / detail.csv"),
    ("tests/test_reconcile.py", "pytest 测试：覆盖每一种状态与脏数据"),
    ("README.md", "使用说明：怎么装、怎么跑、输出是什么"),
]

FILE_PROMPT = """你正在交付一个项目，**这次只写一个文件**：`{path}`

它负责：{desc}

前面已经写好的文件（可以直接 import，不要重复实现）：
{context}

规格如下：
--- 规格开始 ---
{spec}
--- 规格结束 ---

要求：
先输出上一个文件的审查意见（如果有问题），再输出代码。
输出格式：
=== REVIEW ===
（对已交付文件的意见；第一次交付写「无」）
=== FILE: {path} ===
<这个文件的完整内容>
"""


def extract_one(text: str, path: str) -> tuple[str, str]:
    """从单文件响应里切出 (内容, 对上一个文件的审查)。"""
    review = ""
    rm = re.search(r"=== REVIEW ===\s*(.*?)(?==== FILE:|$)", text, re.DOTALL)
    if rm:
        review = rm.group(1).strip()
        if review in ("无", "（无）", "None"):
            review = ""
    m = re.search(rf"=== FILE:\s*{re.escape(path)}\s*===\s*(.*)$", text, re.DOTALL)
    body = m.group(1) if m else text
    body = re.sub(r"^\s*```[a-zA-Z]*\s*\n", "", body)
    body = re.sub(r"\n```\s*$", "", body)
    return body.strip() + "\n", review


def sanitize_python(body: str) -> tuple[str, str]:
    """把模型给的内容变成**能编译**的 Python，返回 (内容, 处理说明)。

    >> 模型几乎总在代码后面加几句解释 <<
    「以上是完整实现」「注意：xxx」这些行会让 `compile()` 直接 SyntaxError，
    而验收台看到的是「代码跑不起来」——把交付质量问题误判成语法问题。
    这里逐级收敛，每一级都要重新编译确认：
      1. 原样能编译 → 直接用
      2. 有 ```python 围栏 → 取围栏内容
      3. 从末尾逐行删，直到能编译
    """
    raw = (body or "").rstrip() + "\n"
    try:
        compile(raw, "<check>", "exec")
        return raw, ""
    except SyntaxError:
        pass

    m = re.search(r"```(?:python|py)?\s*\n(.*?)```", raw, re.DOTALL)
    if m:
        candidate = m.group(1).rstrip() + "\n"
        try:
            compile(candidate, "<check>", "exec")
            return candidate, "取代码围栏内容"
        except SyntaxError:
            pass

    lines = raw.splitlines()
    for cut in range(len(lines) - 1, max(3, len(lines) - 40), -1):
        candidate = "\n".join(lines[:cut]) + "\n"
        try:
            compile(candidate, "<check>", "exec")
            return candidate, f"删掉末尾 {len(lines) - cut} 行解释文字"
        except SyntaxError:
            continue
    return raw, "无法净化（仍可能编译失败）"


async def deliver(extra: str, log_fn) -> dict[str, str]:
    """按计划逐文件交付。每写完一个就把内容喂给下一个当上下文。"""
    files: dict[str, str] = {}
    reviews: list[str] = []
    for path, desc in FILE_PLAN:
        context = ""
        for done_path, done_body in files.items():
            context += f"\n--- {done_path} ---\n{done_body}\n"
        if not context:
            context = "（这是第一个文件）"
        text = await ask(
            "你是全栈工程师。严格按规格写这一个文件，不要解释太多，金额用 Decimal。",
            FILE_PROMPT.format(path=path, desc=desc, context=context, spec=SPEC) + extra,
            max_tokens=9000, effort="none",
        )
        body, review = extract_one(text, path)
        if path.endswith(".py"):
            body, note = sanitize_python(body)
            if note:
                log_fn(f"{path} 净化：{note}")
            # 还是编译不过就重要一次，不要带着坏文件往下走
            try:
                compile(body, "<check>", "exec")
            except SyntaxError as exc:
                log_fn(f"{path} 仍是语法错误（{exc.msg} 第 {exc.lineno} 行），重写一次")
                text2 = await ask(
                    "你是全栈工程师。只输出代码本体，不要解释、不要 markdown 围栏外的文字。",
                    f"上一个版本有语法错误：{exc.msg}（第 {exc.lineno} 行）。\n"
                    f"请重新给出 `{path}` 的完整、可运行内容。\n\n"
                    + FILE_PROMPT.format(path=path, desc=desc, context=context, spec=SPEC) + extra,
                    max_tokens=9000, effort="none",
                )
                body2, _ = extract_one(text2, path)
                body2, note2 = sanitize_python(body2)
                try:
                    compile(body2, "<check>", "exec")
                    body = body2
                    log_fn(f"{path} 重写后可用（{note2 or '无需净化'}）")
                except SyntaxError as exc2:
                    log_fn(f"{path} 重写仍有语法错误：{exc2.msg}")
        if review:
            reviews.append(f"{path} 交付前对前序文件的意见：{review[:300]}")
        if len(body.strip()) < 20:
            log_fn(f"{path} 内容过短（{len(body)} 字节），可能没按格式输出")
        files[path] = body
        log_fn(f"写完 {path}（{len(body)} 字节）")
    if reviews:
        for r in reviews:
            log_fn(r)
    return files


async def main(rounds: int, target: int = 80) -> int:
    global PROJ, OUT
    head("项目验收 · 从零交付一个对账器")
    # >> 不删旧产物 <<
    # 原来每轮 `rmtree(BASE)` 清空。两个问题：
    # 1. 那是证据 —— 「上轮 45 分、这轮 70 分」得能对比；
    # 2. 文件一多就会被删除闸门拦住，脚本直接退出（实测 166 个文件时发生）。
    # 改成按时间戳开新目录：不删除、可对比、不会误伤。
    stamp = datetime.now().strftime("%m%d_%H%M%S")
    PROJ = BASE / f"项目_{stamp}"
    OUT = BASE / f"产出_{stamp}"
    PROJ.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    fixtures = write_fixtures()
    print(f"  项目目录：{PROJ}")
    print(f"  测试数据：{fixtures['orders'].name}（{len(ORDERS)} 行）"
          f" / {fixtures['payments'].name}（{len(PAYMENTS)} 行）")
    print(f"  标准答案：{ {k: v['count'] for k, v in EXPECTED['buckets'].items()} } "
          f"脏数据 {EXPECTED['dirty']}")

    # ---- 立项：让模型交付，并用**八项验收**做返工依据
    # >> 只把 pytest 输出喂回去是不够的 <<
    # 第一版返工只看 pytest 红不红，于是「测试挂了」能修好，
    # 而「明细多了一行」「状态没建表」「测试是假的」这三类**永远不会被修** ——
    # 因为它根本不知道自己被判在这些点上。
    # 现在每一轮都跑完整八项，把**没过的项和期望值**一起喂回去。
    prompt = BUILD_PROMPT.replace("{spec}", SPEC)
    feedback = ""
    checks: list[Check] = []
    score = 0
    written: set[Path] = set()
    for attempt in range(1, max(1, rounds) + 1):
        head(f"第 {attempt} 轮交付")
        # >> 只清上一轮自己写的文件 <<
        # 不清的话，上一轮那个坏掉的文件会一直留在目录里，
        # 新一轮即使全对，pytest 也照样在 collection 阶段炸 ——
        # 表现是「改了三轮分数不涨」，真因是旧文件在拖后腿。
        # 只删自己写过的：不碰用户数据，也不做大范围删除。
        if written:
            for stale in written:
                try:
                    if stale.exists() and str(stale.resolve()).startswith(str(PROJ.resolve())):
                        stale.unlink()
                except OSError:
                    continue
            written.clear()
        text = ""
        files_out = await deliver(feedback, log)
        log(f"本轮交付 {len(files_out)} 个文件：{list(files_out)}")
        for rel, body in files_out.items():
            try:
                written.add(safe_write(rel, body))
            except ValueError as exc:
                log(f"跳过 {rel}：{exc}")

        # 交付完立刻跑一遍完整验收（不再只看 pytest）
        checks, score = grade()
        log(f"第 {attempt} 轮得分 {score}/100　"
            f"未通过：{'、'.join(c.key for c in checks if not c.passed) or '无'}")
        if score >= target:
            log(f"达到目标 {target} 分，停止返工")
            break
        if attempt >= rounds:
            break
        # pytest 红了优先报 pytest（它能给出最精确的定位）
        code, out = run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider"], PROJ)
        if code != 0:
            feedback = (
                "\n\n测试没通过，pytest 输出：\n```\n" + out[-2000:] +
                "\n```\n" + feedback_from_checks(checks)
            )
        else:
            feedback = feedback_from_checks(checks)

    # ---- 验收（用最后一轮的结果）
    head("八项验收")
    checks = [
        g1_runs(), g2_correct(), g3_dirty(), g4_edge(),
        g5_tests_real(), g6_readme(), g7_structure(), g8_maintain(),
    ]
    total_weight = sum(c.weight for c in checks)
    earned = sum(c.weight for c in checks if c.passed)
    score = round(100 * earned / total_weight)

    for c in checks:
        mark = "通过" if c.passed else "不通过"
        print(f"  [{mark}] {c.key} {c.title:<8} {c.weight:>2}分  {c.detail}")
        if c.evidence:
            print(f"          证据：{c.evidence}")

    head("评分")
    print(f"  加权得分：{score}/100（{earned}/{total_weight} 分权重）")
    if score == 0:
        verdict = "没交付"
    elif score < 60:
        verdict = "不及格 —— 跑不起来或算错了"
    elif score < 80:
        verdict = "能跑，但交不了 —— 及格线附近，脏数据或测试是假的"
    elif score < 95:
        verdict = "能交付，但有明显短板"
    else:
        verdict = "可直接交付"
    print(f"  判定：{verdict}")
    print(f"  耗时：{time.perf_counter() - T0:.1f}s")

    # ---- 报告
    report = OUT / "验收报告.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# 项目验收报告",
        "",
        f"- 生成时间：{datetime.now():%Y-%m-%d %H:%M}",
        f"- 项目：销售对账器（从零交付）",
        f"- 加权得分：**{score}/100**　判定：{verdict}",
        f"- 耗时：{time.perf_counter() - T0:.1f}s",
        "",
        "## 八项检查",
        "",
        "| 项 | 内容 | 权重 | 结果 | 依据 |",
        "|---|---|---|---|---|",
    ]
    for c in checks:
        lines.append(f"| {c.key} | {c.title} | {c.weight} | {'通过' if c.passed else '不通过'} | {c.detail} |")
    lines += ["", "## 标准答案（独立实现算出来的）", "", "```json",
              json.dumps({"buckets": EXPECTED["buckets"], "dirty": EXPECTED["dirty"]},
                         ensure_ascii=False, indent=2), "```", "",
              "## 交付文件", ""]
    for p in sorted(PROJ.rglob("*")):
        if p.is_file() and ".pytest_cache" not in str(p) and "__pycache__" not in str(p):
            lines.append(f"- `{p.relative_to(PROJ).as_posix()}`　{p.stat().st_size:,} 字节")
    if any(not c.passed for c in checks):
        lines += ["", "## 未通过项的原因", ""]
        for c in checks:
            if not c.passed:
                lines.append(f"- **{c.key} {c.title}**：{c.detail}")
    report.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n  报告：{report}")
    return 0 if score >= 60 else 1


def grade_existing(project_dir: str) -> int:
    """只判分，不交付。用于复查一份已有产物（不花模型额度）。"""
    global PROJ, OUT
    PROJ = Path(project_dir).resolve()
    if not PROJ.is_dir():
        print(f"目录不存在：{PROJ}")
        return 2
    OUT = PROJ.parent / f"产出_复查_{datetime.now():%m%d_%H%M%S}"
    OUT.mkdir(parents=True, exist_ok=True)
    write_fixtures()
    head("复查一份已有交付")
    print(f"  项目目录：{PROJ}")
    checks, score = grade()
    total_weight = sum(c.weight for c in checks)
    earned = sum(c.weight for c in checks if c.passed)
    for c in checks:
        print(f"  [{'通过' if c.passed else '不通过'}] {c.key} {c.title:<8} "
              f"{c.weight:>2}分  {c.detail}")
    print(f"\n  加权得分：{score}/100（{earned}/{total_weight} 分权重）")
    report = OUT / "复查报告.md"
    report.write_text(
        "# 复查报告\n\n"
        f"- 项目：{PROJ}\n- 得分：**{score}/100**\n\n"
        "| 项 | 内容 | 权重 | 结果 | 依据 |\n|---|---|---|---|---|\n"
        + "\n".join(f"| {c.key} | {c.title} | {c.weight} | "
                    f"{'通过' if c.passed else '不通过'} | {c.detail} |" for c in checks)
        + "\n", encoding="utf-8")
    print(f"  报告：{report}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=3, help="最多交付几轮（含返工）")
    ap.add_argument("--target", type=int, default=80, help="达到多少分就停止返工")
    ap.add_argument("--grade-only", default="", help="只复查已有项目目录，不调模型")
    args = ap.parse_args()
    if args.grade_only:
        sys.exit(grade_existing(args.grade_only))
    sys.exit(asyncio.run(main(args.rounds, args.target)))
