"""企业后端并发自测：租户、API Key、额度事务、按用户隔离、审计。"""

from __future__ import annotations

import concurrent.futures
import os
import shutil
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
os.environ["WDA_STORAGE_ROOT"] = tempfile.mkdtemp(prefix="agentteam-enterprise-")
sys.path.insert(0, str(_ROOT))

from wda import enterprise  # noqa: E402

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
    created = enterprise.bootstrap("测试企业", "owner@example.com")
    check("初始化租户与 owner Key", bool(created and created["api_key"].startswith("atk_")))
    owner = enterprise.resolve_key(created["api_key"])
    check("Key 能解析出租户身份", bool(owner and owner["role"] == "owner"
                                      and owner["uid"].startswith("ent:")))
    tenant = owner["tenant_id"]

    alice = enterprise.create_user(tenant, "alice@example.com", "Alice", "member")
    bob = enterprise.create_user(tenant, "bob@example.com", "Bob", "member")
    alice_raw, alice_key = enterprise.create_key(
        tenant, alice["id"], label="alice", monthly_tokens=1000)
    bob_raw, bob_key = enterprise.create_key(tenant, bob["id"], label="bob")
    alice_ctx = enterprise.resolve_key(alice_raw)
    bob_ctx = enterprise.resolve_key(bob_raw)
    check("不同 Key 解析到不同用户", alice_ctx["user_id"] != bob_ctx["user_id"])
    check("Key 只存哈希，不存明文", "key_hash" not in alice_key
          and enterprise.list_keys(tenant)[0]["prefix"].startswith("atk_"))

    enterprise.record_usage(owner, prompt=10, completion=5, total=15, model="m", provider="p")
    check("单次用量入账", enterprise.usage_summary(tenant)["total"] == 15)

    successes: list[int] = []
    quota_errors: list[int] = []
    lock = __import__("threading").Lock()

    def worker(index: int) -> None:
        try:
            enterprise.record_usage(alice_ctx, prompt=60, completion=40, total=100,
                                    model="m", provider="p")
            with lock:
                successes.append(index)
        except enterprise.EnterpriseQuotaExceeded:
            with lock:
                quota_errors.append(index)
        except Exception as exc:  # noqa: BLE001
            with lock:
                quota_errors.append(index)
                print("并发异常：", type(exc).__name__, exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
        list(pool.map(worker, range(20)))

    used = enterprise.usage_summary(tenant, user_id=alice["id"])["total"]
    check("并发额度不超卖：1000 额度只成功 10 次", len(successes) == 10, str(len(successes)))
    check("并发超额被拒：另外 10 次明确失败", len(quota_errors) == 10, str(len(quota_errors)))
    check("并发后账本精确等于 1000", used == 1000, str(used))

    enterprise.record_usage(bob_ctx, prompt=7, completion=3, total=10, model="m2", provider="p2")
    alice_total = enterprise.usage_summary(tenant, user_id=alice["id"])["total"]
    bob_total = enterprise.usage_summary(tenant, user_id=bob["id"])["total"]
    check("按用户隔离", alice_total == 1000 and bob_total == 10, f"{alice_total}/{bob_total}")

    check("审计有记录", len(enterprise.list_audit(tenant)) >= 5)
    check("Key 撤销后不能再解析", enterprise.revoke_key(alice_key["id"], tenant)
          and enterprise.resolve_key(alice_raw) is None)
    check("角色权限：viewer 不能写", not enterprise.allowed("viewer", "POST", "/api/settings"))
    check("角色权限：admin 可以改设置", enterprise.allowed("admin", "POST", "/api/settings"))
    check("角色权限：member 不能调 MCP/命令面", not enterprise.allowed("member", "POST", "/api/mcp/call"))
    check("角色权限：member 可以建自己的会话", enterprise.allowed("member", "POST", "/api/sessions/create"))

    # SSO 可信头：未配置 secret 时必须拒绝，配置后能落到租户用户。
    os.environ.pop("WDA_ENTERPRISE_TRUSTED_AUTH", None)
    check("SSO 未启用时拒绝", enterprise.trusted_sso({
        "x-forwarded-email": "sso@example.com",
        "x-enterprise-secret": "bad",
    }) is None)
    os.environ["WDA_ENTERPRISE_TRUSTED_AUTH"] = "1"
    os.environ["WDA_ENTERPRISE_TRUSTED_SECRET"] = "secret"
    sso = enterprise.trusted_sso({
        "x-forwarded-email": "sso@example.com",
        "x-forwarded-user": "SSO User",
        "x-forwarded-groups": "members",
        "x-enterprise-secret": "secret",
    })
    check("SSO 可信头可落到租户用户", bool(sso and sso["email"] == "sso@example.com"))

    # 账单导入对账
    enterprise.import_billing(tenant, "p", "2026-12", 1000, 1.2, "manual")
    rec = enterprise.reconcile_billing(tenant, "p", "2026-12")
    check("账单对账能算差异", rec["billed_tokens"] == 1000 and rec["local_tokens"] == 1015
          and rec["diff_tokens"] == 15, str(rec))
finally:
    shutil.rmtree(os.environ["WDA_STORAGE_ROOT"], ignore_errors=True)

print(f"\n结果：通过 {passed} / {passed + failed}，失败 {failed}")
raise SystemExit(0 if failed == 0 else 1)
