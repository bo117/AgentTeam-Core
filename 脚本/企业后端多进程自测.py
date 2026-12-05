"""企业账本多进程并发自测：SQLite WAL 下额度不超卖。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if "--worker" not in sys.argv:
    os.environ.setdefault("WDA_STORAGE_ROOT", tempfile.mkdtemp(prefix="agentteam-multiproc-"))
sys.path.insert(0, str(_ROOT))


def worker() -> int:
    key = sys.argv[2]
    count = int(sys.argv[3])
    tokens = int(sys.argv[4])
    from wda import enterprise

    ctx = enterprise.resolve_key(key)
    if not ctx:
        print("ok=0 quota=0 bad_key=1")
        return 2
    ok = 0
    quota = 0
    for _ in range(count):
        try:
            enterprise.record_usage(ctx, prompt=tokens, completion=0, total=tokens,
                                    model="m", provider="p")
            ok += 1
        except enterprise.EnterpriseQuotaExceeded:
            quota += 1
    print(f"ok={ok} quota={quota} bad_key=0")
    return 0


def main() -> int:
    from wda import enterprise

    created = enterprise.bootstrap("多进程测试", "owner@multiproc.test")
    owner = enterprise.resolve_key(created["api_key"])
    tenant = owner["tenant_id"]
    user = enterprise.create_user(tenant, "worker@multiproc.test", "Worker", "member")
    raw, _key = enterprise.create_key(tenant, user["id"], label="workers", monthly_tokens=1000)

    env = dict(os.environ)
    env["WDA_STORAGE_ROOT"] = os.environ["WDA_STORAGE_ROOT"]
    children = [
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--worker", raw, "20", "100"],
            cwd=str(_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(8)
    ]
    ok = quota = bad = 0
    for child in children:
        out, err = child.communicate(timeout=90)
        if child.returncode != 0:
            print("child failed", child.returncode, err[-500:])
            bad += 1
            continue
        parts = dict(item.split("=", 1) for item in out.strip().split())
        ok += int(parts.get("ok", 0))
        quota += int(parts.get("quota", 0))
        bad += int(parts.get("bad_key", 0))

    total = enterprise.usage_summary(tenant, user_id=user["id"])["total"]
    passed = 0
    failed = 0

    def check(name: str, condition: bool, detail: str = "") -> None:
        nonlocal passed, failed
        if condition:
            passed += 1
            print(f"[OK] {name}")
        else:
            failed += 1
            print(f"[!!] {name}  {detail}")

    check("8 个进程都正常退出", bad == 0, str(bad))
    check("并发额度只成功 10 次", ok == 10, str(ok))
    check("其余 150 次明确超额", quota == 150, str(quota))
    check("多进程账本精确等于 1000", total == 1000, str(total))
    shutil.rmtree(os.environ["WDA_STORAGE_ROOT"], ignore_errors=True)
    print(f"\n结果：通过 {passed} / {passed + failed}，失败 {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        raise SystemExit(worker())
    raise SystemExit(main())
