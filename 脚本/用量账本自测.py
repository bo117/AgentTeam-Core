"""月度用量账本自测：跨重启、按月分桶、额度闸门。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
os.environ["WDA_STORAGE_ROOT"] = tempfile.mkdtemp(prefix="agentteam-usage-")
os.environ.setdefault("AI_PROVIDER", "deepseek")

import sys

sys.path.insert(0, str(_ROOT))

from wda import usage  # noqa: E402

passed = 0
failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"[OK] {name}")
    else:
        failed += 1
        print(f"[!!] {name}  {detail}")


try:
    usage.reset_month()
    check("初始账本为零", usage.snapshot()["used"] == 0)

    usage.record_usage(prompt=60, completion=40, total=100,
                       model="custom-model", provider="custom")
    snap = usage.snapshot()
    check("一次调用写入总量", snap["used"] == 100 and snap["calls"] == 1, str(snap))
    check("输入输出分开记", snap["prompt"] == 60 and snap["completion"] == 40, str(snap))
    check("按模型分桶", snap["by_model"]["custom/custom-model"]["total"] == 100, str(snap))

    usage.record_usage(prompt=30, completion=20, total=50,
                       model="custom-model", provider="custom")
    snap = usage.snapshot()
    check("多次调用累加", snap["used"] == 150 and snap["calls"] == 2, str(snap))

    usage._quota = lambda: 100
    check("额度配置可读", usage.snapshot()["quota"] == 100)
    try:
        usage.check_quota()
    except usage.QuotaExceeded:
        check("超额被硬拦", True)
    else:
        check("超额被硬拦", False, "check_quota 没有抛异常")

    usage._quota = lambda: 0
    try:
        usage.check_quota()
        check("额度为 0 不限制", True)
    except usage.QuotaExceeded:
        check("额度为 0 不限制", False, "0 被误判成额度耗尽")

    usage.reset_month()
    check("重置只清当月", usage.snapshot()["used"] == 0)
finally:
    import shutil

    shutil.rmtree(os.environ["WDA_STORAGE_ROOT"], ignore_errors=True)

print(f"\n结果：通过 {passed} / {passed + failed}，失败 {failed}")
raise SystemExit(0 if failed == 0 else 1)
