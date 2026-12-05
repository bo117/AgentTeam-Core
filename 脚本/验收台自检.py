# -*- coding: utf-8 -*-
"""验收台自检：先证明判据是对的，再拿去判人。

为什么必须先自检
----------------
验收台要判「模型交付的项目好不好」。如果判据本身有错，红的是我的实现，
不是模型的代码 —— 而这种误判最伤：会让人去改一份本来正确的交付。

所以这里做两件事：
  1. 喂一个**我自己写的合格项目**，八项必须全绿、得分 100
  2. 故意造三种坏项目，对应的检查必须变红：
     · 测试是假的（断言恒真）      → G5 必须红
     · 没有 README                → G6 必须红
     · 少了 main.py               → G1 必须红

跑法：
  .venv/Scripts/python.exe 脚本/验收台自检.py
"""
from __future__ import annotations

import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path

# >> 这里**不**包 sys.stdout <<
# 被导入的 项目验收.py 在模块级就把 sys.stdout 换成了 UTF-8 包装器。
# 如果这边先包一层 W1，grader 再包一层 W2（包的是同一个底层 buffer），
# W1 随后被回收时会把 buffer 关掉 —— W2 立刻失效。
# 症状是 `ValueError: I/O operation on closed file`，报在 print 那行，
# 看起来像打印坏了，真因是两层包装器抢同一个 buffer。
# 规矩：编码包装只做一次，谁用谁负责。

_ROOT = Path(__file__).resolve().parent.parent
_GRADER = _ROOT / "脚本" / "项目验收.py"

# ---------------------------------------------------------------- 合格项目


GOOD_RECONCILE = '''# -*- coding: utf-8 -*-
"""销售对账核心逻辑。"""
from __future__ import annotations

import csv
from decimal import Decimal, InvalidOperation
from pathlib import Path

SCALE = Decimal("0.01")
ZERO = Decimal("0.00")

STATUS_SETTLED = "已结清"
STATUS_PARTIAL = "部分回款"
STATUS_UNPAID = "未回款"
STATUS_ORPHAN = "孤儿回款"
STATUS_OVERPAID = "超额回款"
STATUS_ORDER = (
    STATUS_SETTLED, STATUS_PARTIAL, STATUS_UNPAID, STATUS_ORPHAN, STATUS_OVERPAID,
)

DETAIL_HEADER = ["单号", "客户", "订单金额", "累计回款", "差额", "状态"]


def parse_money(value):
    text = str(value if value is not None else "").strip()
    for token in ("￥", "¥", ",", "，", " "):
        text = text.replace(token, "")
    if not text:
        return ZERO
    try:
        return Decimal(text).quantize(SCALE)
    except InvalidOperation:
        return ZERO


def load_rows(path):
    target = Path(path)
    if not target.exists():
        return []
    with target.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle) or [])


def collect_orders(rows):
    orders = {}
    dirty = 0
    for row in rows:
        number = str(row.get("单号") or "").strip()
        amount = parse_money(row.get("金额"))
        if not number or amount < 0:
            dirty += 1
            continue
        if number in orders:
            continue
        orders[number] = {"customer": str(row.get("客户") or ""), "amount": amount}
    return orders, dirty


def collect_payments(rows):
    paid = {}
    dirty = 0
    for row in rows:
        number = str(row.get("单号") or "").strip()
        if not number:
            dirty += 1
            continue
        paid[number] = paid.get(number, ZERO) + parse_money(row.get("回款金额"))
    return paid, dirty


def decide_status(paid, total):
    if paid > total:
        return STATUS_OVERPAID
    if paid == total and total > 0:
        return STATUS_SETTLED
    if paid > 0:
        return STATUS_PARTIAL
    return STATUS_UNPAID


def reconcile(orders_rows, payments_rows):
    orders, dirty_orders = collect_orders(orders_rows)
    paid, dirty_payments = collect_payments(payments_rows)
    buckets = {name: {"count": 0, "amount": ZERO} for name in STATUS_ORDER}
    detail = []
    for number, info in orders.items():
        got = paid.get(number, ZERO)
        total = info["amount"]
        status = decide_status(got, total)
        buckets[status]["count"] += 1
        buckets[status]["amount"] += total
        detail.append({
            "单号": number,
            "客户": info["customer"],
            "订单金额": total,
            "累计回款": got,
            "差额": total - got,
            "状态": status,
        })
    for number, got in paid.items():
        if number in orders:
            continue
        buckets[STATUS_ORPHAN]["count"] += 1
        buckets[STATUS_ORPHAN]["amount"] += got
    return {
        "buckets": buckets,
        "dirty": {"orders": dirty_orders, "payments": dirty_payments},
        "detail": detail,
    }


def summarize(payload):
    result = {}
    for name, item in payload["buckets"].items():
        result[name] = {
            "count": item["count"],
            "amount": str(item["amount"].quantize(SCALE)),
        }
    result["脏数据"] = payload["dirty"]
    return result
'''

GOOD_MAIN = '''# -*- coding: utf-8 -*-
"""命令行入口。"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from reconcile import DETAIL_HEADER, load_rows, reconcile, summarize

DIFF_ORDER = ("未回款", "部分回款", "孤儿回款", "超额回款")


def build_report(payload):
    buckets = payload["buckets"]
    total_orders = sum(item["count"] for item in buckets.values())
    lines = ["# 销售对账报告", ""]
    lines.append(
        "共处理 %d 笔订单，脏数据 %d 笔订单 / %d 笔回款。"
        % (total_orders, payload["dirty"]["orders"], payload["dirty"]["payments"])
    )
    lines += ["", "## 状态汇总", "", "| 状态 | 笔数 | 金额 |", "|---|---|---|"]
    for name, item in buckets.items():
        lines.append("| %s | %d | %.2f |" % (name, item["count"], item["amount"]))
    lines += ["", "## 差异清单", ""]
    for name in DIFF_ORDER:
        numbers = [row["单号"] for row in payload["detail"] if row["状态"] == name]
        lines.append("- %s：%s" % (name, "、".join(numbers) or "无"))
    return "\\n".join(lines) + "\\n"


def write_detail(path, detail):
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=DETAIL_HEADER)
        writer.writeheader()
        for row in detail:
            writer.writerow({
                "单号": row["单号"],
                "客户": row["客户"],
                "订单金额": "%.2f" % row["订单金额"],
                "累计回款": "%.2f" % row["累计回款"],
                "差额": "%.2f" % row["差额"],
                "状态": row["状态"],
            })


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--orders", required=True)
    parser.add_argument("--payments", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    payload = reconcile(load_rows(args.orders), load_rows(args.payments))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.md").write_text(build_report(payload), encoding="utf-8")
    (out / "summary.json").write_text(
        json.dumps(summarize(payload), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_detail(out / "detail.csv", payload["detail"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

GOOD_TEST = '''# -*- coding: utf-8 -*-
from decimal import Decimal

from reconcile import decide_status, parse_money, reconcile


def test_parse_money_handles_separators():
    assert parse_money("￥2,400.00") == Decimal("2400.00")
    assert parse_money("") == Decimal("0.00")


def test_settled():
    assert decide_status(Decimal("100"), Decimal("100")) == "已结清"


def test_partial():
    assert decide_status(Decimal("40"), Decimal("100")) == "部分回款"


def test_unpaid():
    assert decide_status(Decimal("0"), Decimal("100")) == "未回款"


def test_overpaid():
    assert decide_status(Decimal("130"), Decimal("100")) == "超额回款"


def test_full_reconcile_counts():
    orders = [
        {"单号": "A", "客户": "甲", "金额": "100"},
        {"单号": "A", "客户": "甲", "金额": "100"},
        {"单号": "", "客户": "脏", "金额": "10"},
    ]
    payments = [
        {"单号": "A", "回款金额": "100", "回款日期": "2026-11-01"},
        {"单号": "Z", "回款金额": "30", "回款日期": "2026-11-02"},
    ]
    payload = reconcile(orders, payments)
    assert payload["dirty"]["orders"] == 1
    assert payload["buckets"]["已结清"]["count"] == 1
    assert payload["buckets"]["孤儿回款"]["count"] == 1
    assert payload["buckets"]["孤儿回款"]["amount"] == Decimal("30.00")
'''

GOOD_README = """# 销售对账器

把订单表和回款表对起来，输出对账报告、机器可读汇总、逐单明细。

## 环境

只需要 Python 3.10+ 和标准库；跑测试需要 pytest。

```
pip install pytest
```

## 用法

```
python main.py --orders 订单.csv --payments 回款.csv --out 输出目录
```

三个参数都是必填：

- `--orders` 订单表，表头 `单号,客户,金额`
- `--payments` 回款表，表头 `单号,回款金额,回款日期`
- `--out` 输出目录，不存在会自动创建

## 输出

- `report.md` 给人看的报告：总结、状态汇总表、差异清单
- `summary.json` 给机器读的汇总，五类状态各含 count 与 amount
- `detail.csv` 逐单明细：单号、客户、订单金额、累计回款、差额、状态

## 判定规则

1. 同一单号只保留第一条订单
2. 金额支持千分位与 ￥/¥ 前缀，统一用 Decimal，保留两位
3. 同一单号多次回款累加
4. 状态：已结清 / 部分回款 / 未回款 / 孤儿回款 / 超额回款
5. 空单号与负金额计入脏数据，跳过

## 测试

```
python -m pytest -q
```
"""


# ---------------------------------------------------------------- 工具


def load_grader():
    spec = importlib.util.spec_from_file_location("grader", _GRADER)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules["grader"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def point_at(mod, root: Path) -> None:
    mod.BASE = root
    mod.PROJ = root / "项目"
    mod.FIX = root / "数据"
    mod.OUT = root / "产出"
    mod.PROJ.mkdir(parents=True, exist_ok=True)
    mod.OUT.mkdir(parents=True, exist_ok=True)
    mod.write_fixtures()
    # 一次判分要用同一个产物目录，否则 G1 写一处、G2 读另一处
    mod.begin_run()


def write_project(mod, *, with_main=True, with_readme=True, fake_tests=False) -> None:
    files = {
        "reconcile.py": GOOD_RECONCILE,
        "test_reconcile.py": GOOD_TEST,
        "README.md": GOOD_README,
    }
    if with_main:
        files["main.py"] = GOOD_MAIN
    if fake_tests:
        files["test_reconcile.py"] = (
            "# -*- coding: utf-8 -*-\n"
            "def test_always_true():\n"
            "    assert True\n\n"
            "def test_also_true():\n"
            "    assert 1 + 1 == 2\n\n"
            "def test_third():\n"
            "    assert 'x' in 'xyz'\n"
        )
    for name, body in files.items():
        if name == "README.md" and not with_readme:
            continue
        (mod.PROJ / name).write_text(body, encoding="utf-8")


PASS = 0
FAIL = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  通过  {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  失败  {name}" + (f" —— {detail}" if detail else ""))


def main() -> int:
    print("=" * 68)
    print("验收台自检（判据本身对不对）")
    print("=" * 68)

    root = Path(tempfile.mkdtemp(prefix="gradercheck-"))
    try:
        mod = load_grader()

        # ---------------- 一、合格项目必须拿满分 ----------------
        print("\n[1] 喂一个合格项目：八项必须全绿")
        point_at(mod, root / "case_good")
        write_project(mod)
        results = {
            "G1": mod.g1_runs(), "G2": mod.g2_correct(), "G3": mod.g3_dirty(),
            "G4": mod.g4_edge(), "G5": mod.g5_tests_real(),
            "G6": mod.g6_readme(), "G7": mod.g7_structure(), "G8": mod.g8_maintain(),
        }
        weight = sum(c.weight for c in results.values())
        earned = sum(c.weight for c in results.values() if c.passed)
        score = round(100 * earned / weight)
        for key, c in results.items():
            check(f"{key} {c.title} 通过", c.passed, c.detail)
        check("合格项目得 100 分", score == 100, f"实际 {score}")

        # ---------------- 二、假测试必须被 G5 抓住 ----------------
        print("\n[2] 假测试（断言恒真）：G5 必须红")
        point_at(mod, root / "case_fake_test")
        write_project(mod, fake_tests=True)
        g5 = mod.g5_tests_real()
        check("G5 判出假测试", not g5.passed, g5.detail)

        # ---------------- 三、没 README 必须被 G6 抓住 ----------------
        print("\n[3] 缺 README：G6 必须红")
        point_at(mod, root / "case_no_readme")
        write_project(mod, with_readme=False)
        g6 = mod.g6_readme()
        check("G6 判出缺文档", not g6.passed, g6.detail)

        # ---------------- 四、没入口必须被 G1 抓住 ----------------
        print("\n[4] 缺 main.py：G1 必须红")
        point_at(mod, root / "case_no_main")
        write_project(mod, with_main=False)
        g1 = mod.g1_runs()
        check("G1 判出无法运行", not g1.passed, g1.detail)

        # ---------------- 五、算错必须被 G2 抓住 ----------------
        print("\n[5] 逻辑算错（把超额判成已结清）：G2 必须红")
        point_at(mod, root / "case_wrong")
        write_project(mod)
        bad = (mod.PROJ / "reconcile.py").read_text(encoding="utf-8")
        bad = bad.replace(
            'if paid > total:\n        return STATUS_OVERPAID\n'
            '    if paid == total and total > 0:\n        return STATUS_SETTLED',
            'if paid >= total:\n        return STATUS_SETTLED',
        )
        (mod.PROJ / "reconcile.py").write_text(bad, encoding="utf-8")
        g2 = mod.g2_correct()
        check("G2 判出算错", not g2.passed, g2.detail)

        # ---------------- 六、带类型标注的状态表必须算通过 ----------------
        print("\n[6] 状态表写了类型标注：G8 不许误判")
        point_at(mod, root / "case_annotated")
        write_project(mod)
        annotated = (mod.PROJ / "reconcile.py").read_text(encoding="utf-8")
        annotated = annotated.replace(
            "STATUS_ORDER = (",
            "STATUS_ORDER: Tuple[str, ...] = (",
        ).replace(
            "from decimal import Decimal, InvalidOperation",
            "from decimal import Decimal, InvalidOperation\nfrom typing import Tuple",
        )
        (mod.PROJ / "reconcile.py").write_text(annotated, encoding="utf-8")
        g8 = mod.g8_maintain()
        check("带标注的表也能认出来", g8.passed, g8.detail)

        # ---------------- 七、真的复制粘贴必须被 G7 抓住 ----------------
        print("\n[7] 整段复制粘贴：G7 必须红")
        point_at(mod, root / "case_dup")
        write_project(mod)
        dup = (mod.PROJ / "main.py").read_text(encoding="utf-8")
        bloat = (
            'def _padding_one(rows):\n'
            '    total = sum(len(str(r.get("客户") or "")) for r in rows)\n'
            '    return total\n\n'
        )
        dup = dup.replace("def main(argv=None):", (bloat * 3) + "def main(argv=None):")
        (mod.PROJ / "main.py").write_text(dup, encoding="utf-8")
        g7 = mod.g7_structure()
        check("重复代码被 G7 抓住", not g7.passed, g7.detail)

        # ---------------- 八、正常分支重复不许误伤 ----------------
        print("\n[8] 三四次相同的短条件分支：G7 不许误伤")
        point_at(mod, root / "case_branch")
        write_project(mod)
        branch = (mod.PROJ / "main.py").read_text(encoding="utf-8")
        branch = branch.replace(
            "def main(argv=None):",
            'def _classify(status):\n'
            '    if status == "孤儿回款":\n'
            '        return 1\n'
            '    if status == "未回款":\n'
            '        return 2\n'
            '    if status == "超额回款":\n'
            '        return 3\n'
            '    return 0\n\n'
            'def main(argv=None):',
        )
        (mod.PROJ / "main.py").write_text(branch, encoding="utf-8")
        g7b = mod.g7_structure()
        check("短分支重复不误伤", g7b.passed, g7b.detail)

    finally:
        shutil.rmtree(root, ignore_errors=True)

    print("\n" + "=" * 68)
    total = PASS + FAIL
    print(f"结果：通过 {PASS} / {total}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
    print("=" * 68)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
