"""企业后端控制面：租户、用户、API Key、RBAC、额度、审计。

边界说明
--------
这是**后端**控制面，不依赖前端。桌面版默认不启用；设置
``WDA_ENTERPRISE_MODE=1`` 后，``MiniApp`` 会接受
``Authorization: Bearer atk_...``，把请求绑定到租户用户，并通过
``identity`` 的请求上下文把现有按 uid 存储的会话/任务/空间隔离到该用户。

存储用 SQLite WAL：
  · 同机多进程可以并发读写；
  · 跨主机多副本需要换成 PostgreSQL，本模块的 SQL 已经尽量保持标准，
    但当前没有引入数据库驱动，不能声称已经支持跨主机。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import DATA_DIR
from .logging_setup import get_logger

log = get_logger("enterprise")

ROLES = ("viewer", "member", "admin", "owner")
_RANK = {name: index for index, name in enumerate(ROLES)}


class EnterpriseError(RuntimeError):
    pass


class EnterpriseQuotaExceeded(EnterpriseError):
    pass


def enabled() -> bool:
    import os

    return os.environ.get("WDA_ENTERPRISE_MODE", "").strip() == "1"


def _db_path() -> Path:
    return DATA_DIR / "企业" / "enterprise.db"


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  email TEXT NOT NULL,
  name TEXT NOT NULL,
  role TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  UNIQUE(tenant_id, email)
);
CREATE TABLE IF NOT EXISTS api_keys (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  user_id TEXT NOT NULL REFERENCES users(id),
  key_hash TEXT NOT NULL UNIQUE,
  prefix TEXT NOT NULL,
  label TEXT NOT NULL,
  role TEXT NOT NULL,
  monthly_tokens INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  last_used_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS usage_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  key_id TEXT NOT NULL,
  month TEXT NOT NULL,
  model TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  prompt INTEGER NOT NULL DEFAULT 0,
  completion INTEGER NOT NULL DEFAULT 0,
  total INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_tenant_month ON usage_events(tenant_id, month);
CREATE INDEX IF NOT EXISTS idx_usage_key_month ON usage_events(key_id, month);
CREATE TABLE IF NOT EXISTS audit_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tenant_id TEXT NOT NULL DEFAULT '',
  user_id TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  peer TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_tenant ON audit_events(tenant_id, created_at);
CREATE TABLE IF NOT EXISTS billing_imports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tenant_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  month TEXT NOT NULL,
  total_tokens INTEGER NOT NULL,
  amount_usd REAL NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  UNIQUE(tenant_id, provider, month, source)
);
"""


def _init() -> None:
    with _connect() as conn:
        conn.executescript(_SCHEMA)


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _now() -> float:
    return time.time()


def _month() -> str:
    return time.strftime("%Y-%m", time.gmtime())


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def bootstrap(tenant_name: str = "默认企业", email: str = "admin@local") -> dict[str, Any] | None:
    """没有租户时创建第一个 owner 和一把 Key。已有租户则返回 None。"""
    _init()
    with _connect() as conn:
        if conn.execute("SELECT 1 FROM tenants LIMIT 1").fetchone():
            return None
        tenant_id = _id("ten")
        user_id = _id("usr")
        now = _now()
        conn.execute("INSERT INTO tenants(id,name,active,created_at) VALUES(?,?,1,?)",
                     (tenant_id, tenant_name, now))
        conn.execute(
            "INSERT INTO users(id,tenant_id,email,name,role,active,created_at) VALUES(?,?,?,?,?,1,?)",
            (user_id, tenant_id, email, "管理员", "owner", now),
        )
        raw = "atk_" + secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO api_keys(id,tenant_id,user_id,key_hash,prefix,label,role,monthly_tokens,active,created_at) "
            "VALUES(?,?,?,?,?,?,?,0,1,?)",
            (_id("key"), tenant_id, user_id, _hash(raw), raw[:12], "bootstrap", "owner", now),
        )
    audit("bootstrap", tenant_id=tenant_id, user_id=user_id, target=tenant_id)
    return {"tenant_id": tenant_id, "user_id": user_id, "api_key": raw, "email": email}


def create_tenant(name: str, *, actor: dict[str, Any] | None = None) -> dict[str, Any]:
    _init()
    name = str(name or "").strip()[:120]
    if not name:
        raise EnterpriseError("租户名不能为空")
    tenant_id = _id("ten")
    with _connect() as conn:
        conn.execute("INSERT INTO tenants(id,name,active,created_at) VALUES(?,?,1,?)",
                     (tenant_id, name, _now()))
    audit("tenant.create", tenant_id=tenant_id, user_id=(actor or {}).get("user_id", ""),
          target=tenant_id, detail=name)
    return {"id": tenant_id, "name": name, "active": True}


def list_tenants() -> list[dict[str, Any]]:
    _init()
    with _connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id,name,active,created_at FROM tenants ORDER BY created_at")]


def create_user(tenant_id: str, email: str, name: str = "", role: str = "member",
                *, actor: dict[str, Any] | None = None) -> dict[str, Any]:
    _init()
    email = str(email or "").strip().lower()[:200]
    if not email:
        raise EnterpriseError("邮箱不能为空")
    role = role if role in ROLES else "member"
    user_id = _id("usr")
    with _connect() as conn:
        tenant = conn.execute("SELECT id FROM tenants WHERE id=? AND active=1", (tenant_id,)).fetchone()
        if not tenant:
            raise EnterpriseError("租户不存在或已停用")
        try:
            conn.execute(
                "INSERT INTO users(id,tenant_id,email,name,role,active,created_at) VALUES(?,?,?,?,?,1,?)",
                (user_id, tenant_id, email, (name or email)[:120], role, _now()),
            )
        except sqlite3.IntegrityError as exc:
            raise EnterpriseError("这个邮箱已在当前租户中") from exc
    audit("user.create", tenant_id=tenant_id, user_id=(actor or {}).get("user_id", ""),
          target=user_id, detail=f"{email} {role}")
    return {"id": user_id, "tenant_id": tenant_id, "email": email,
            "name": name or email, "role": role, "active": True}


def list_users(tenant_id: str) -> list[dict[str, Any]]:
    _init()
    with _connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id,tenant_id,email,name,role,active,created_at FROM users "
            "WHERE tenant_id=? ORDER BY created_at", (tenant_id,))]


def create_key(tenant_id: str, user_id: str, *, label: str = "",
               monthly_tokens: int = 0, role: str = "", actor: dict[str, Any] | None = None
               ) -> tuple[str, dict[str, Any]]:
    _init()
    raw = "atk_" + secrets.token_urlsafe(32)
    with _connect() as conn:
        user = conn.execute(
            "SELECT id,tenant_id,role,email,name FROM users WHERE id=? AND tenant_id=? AND active=1",
            (user_id, tenant_id),
        ).fetchone()
        if not user:
            raise EnterpriseError("用户不存在或已停用")
        key_role = role if role in ROLES else str(user["role"])
        key_id = _id("key")
        conn.execute(
            "INSERT INTO api_keys(id,tenant_id,user_id,key_hash,prefix,label,role,monthly_tokens,active,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,1,?)",
            (key_id, tenant_id, user_id, _hash(raw), raw[:12], (label or "api")[:120],
             key_role, max(0, int(monthly_tokens or 0)), _now()),
        )
    audit("key.create", tenant_id=tenant_id, user_id=(actor or {}).get("user_id", ""),
          target=key_id, detail=f"role={key_role} quota={monthly_tokens}")
    return raw, {"id": key_id, "tenant_id": tenant_id, "user_id": user_id,
                 "prefix": raw[:12], "label": label or "api", "role": key_role,
                 "monthly_tokens": max(0, int(monthly_tokens or 0)), "active": True}


def list_keys(tenant_id: str) -> list[dict[str, Any]]:
    _init()
    with _connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id,tenant_id,user_id,prefix,label,role,monthly_tokens,active,created_at,last_used_at "
            "FROM api_keys WHERE tenant_id=? ORDER BY created_at", (tenant_id,))]


def revoke_key(key_id: str, tenant_id: str, *, actor: dict[str, Any] | None = None) -> bool:
    _init()
    with _connect() as conn:
        cur = conn.execute("UPDATE api_keys SET active=0 WHERE id=? AND tenant_id=?",
                           (key_id, tenant_id))
        ok = cur.rowcount > 0
    if ok:
        audit("key.revoke", tenant_id=tenant_id, user_id=(actor or {}).get("user_id", ""),
              target=key_id)
    return ok


def resolve_key(raw: str) -> dict[str, Any] | None:
    raw = str(raw or "").strip()
    if not raw.startswith("atk_") or len(raw) < 20:
        return None
    _init()
    with _connect() as conn:
        row = conn.execute(
            "SELECT k.id AS key_id,k.tenant_id,k.user_id,k.role,k.monthly_tokens,"
            "k.active AS key_active,u.email,u.name,u.role AS user_role,u.active AS user_active,"
            "t.name AS tenant_name,t.active AS tenant_active "
            "FROM api_keys k JOIN users u ON u.id=k.user_id JOIN tenants t ON t.id=k.tenant_id "
            "WHERE k.key_hash=?",
            (_hash(raw),),
        ).fetchone()
        if not row or not row["key_active"] or not row["user_active"] or not row["tenant_active"]:
            return None
        now = _now()
        conn.execute("UPDATE api_keys SET last_used_at=? WHERE id=?", (now, row["key_id"]))
        role = row["role"] if _RANK.get(row["role"], 0) >= _RANK.get(row["user_role"], 0) else row["user_role"]
        return {
            "key_id": row["key_id"],
            "tenant_id": row["tenant_id"],
            "tenant_name": row["tenant_name"],
            "user_id": row["user_id"],
            "email": row["email"],
            "name": row["name"],
            "role": role,
            "monthly_tokens": int(row["monthly_tokens"] or 0),
            "uid": f"ent:{row['tenant_id']}:{row['user_id']}",
            "source": "api_key",
        }


def trusted_sso(headers: dict[str, str], *, tenant_id: str = "") -> dict[str, Any] | None:
    """反向代理 SSO：oauth2-proxy / Authentik 把身份放进可信头。

    只有同时满足下面两条才认：
      1. 环境变量 ``WDA_ENTERPRISE_TRUSTED_AUTH=1``；
      2. ``X-Enterprise-Secret`` 等于 ``WDA_ENTERPRISE_TRUSTED_SECRET``。
    这样即使服务被直接访问，也不能靠伪造一个邮箱头冒充管理员。
    """
    import os

    if os.environ.get("WDA_ENTERPRISE_TRUSTED_AUTH", "").strip() != "1":
        return None
    expected = os.environ.get("WDA_ENTERPRISE_TRUSTED_SECRET", "").strip()
    if not expected or not secrets.compare_digest(headers.get("x-enterprise-secret", ""), expected):
        return None
    email = (headers.get("x-forwarded-email") or headers.get("x-auth-request-email") or "").strip().lower()
    if not email:
        return None
    name = (headers.get("x-forwarded-user") or headers.get("x-auth-request-user") or email).strip()
    groups = (headers.get("x-forwarded-groups") or headers.get("x-auth-request-groups") or "").lower()
    role = "owner" if "owner" in groups else "admin" if "admin" in groups else "member"
    _init()
    with _connect() as conn:
        tenant = conn.execute(
            "SELECT id,name FROM tenants WHERE (?='' OR id=?) AND active=1 ORDER BY created_at LIMIT 1",
            (tenant_id, tenant_id),
        ).fetchone()
        if not tenant:
            return None
        user = conn.execute(
            "SELECT id,email,name,role,active FROM users WHERE tenant_id=? AND email=?",
            (tenant["id"], email),
        ).fetchone()
        if not user:
            user_id = _id("usr")
            conn.execute(
                "INSERT INTO users(id,tenant_id,email,name,role,active,created_at) VALUES(?,?,?,?,?,1,?)",
                (user_id, tenant["id"], email, name[:120], role, _now()),
            )
            user = conn.execute(
                "SELECT id,email,name,role,active FROM users WHERE id=?", (user_id,)
            ).fetchone()
        if not user or not user["active"]:
            return None
        effective_role = role if _RANK.get(role, 0) > _RANK.get(str(user["role"]), 0) else str(user["role"])
        return {
            "key_id": "",
            "tenant_id": tenant["id"],
            "tenant_name": tenant["name"],
            "user_id": user["id"],
            "email": user["email"],
            "name": user["name"],
            "role": effective_role,
            "monthly_tokens": 0,
            "uid": f"ent:{tenant['id']}:{user['id']}",
            "source": "sso",
        }


def allowed(role: str, method: str, path: str) -> bool:
    rank = _RANK.get(role, 0)
    admin_prefixes = (
        "/api/enterprise/admin", "/api/enterprise/tenants", "/api/enterprise/users",
        "/api/enterprise/keys", "/api/enterprise/audit", "/api/enterprise/billing",
        "/api/settings", "/api/appsettings/", "/api/mcp/", "/api/skills/",
        "/api/plugins/", "/api/datapack/", "/api/connectors/", "/api/mail/",
        "/api/wechat/", "/api/devices/", "/api/updates/", "/api/quit",
        "/api/profile/delete", "/api/employees/templates/",
    )
    if path.startswith(admin_prefixes):
        return rank >= _RANK["admin"]
    if method in ("GET", "HEAD"):
        return rank >= _RANK["viewer"]
    return rank >= _RANK["member"]


def check_key_quota(ctx: dict[str, Any]) -> None:
    limit = int(ctx.get("monthly_tokens") or 0)
    if limit <= 0:
        return
    used = key_used(str(ctx.get("key_id") or ""), _month())
    if used >= limit:
        raise EnterpriseQuotaExceeded(
            f"这个 API Key 本月额度已用完：已用 {used:,} / 额度 {limit:,}。"
        )


def key_used(key_id: str, month: str) -> int:
    if not key_id:
        return 0
    _init()
    with _connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(total),0) AS used FROM usage_events WHERE key_id=? AND month=?",
            (key_id, month),
        ).fetchone()
        return int(row["used"] if row else 0)


def record_usage(ctx: dict[str, Any], *, prompt: int = 0, completion: int = 0,
                 total: int = 0, model: str = "", provider: str = "") -> None:
    """在一个 IMMEDIATE 事务里检查额度并写入，避免并发把额度冲爆。"""
    key_id = str(ctx.get("key_id") or "")
    tenant_id = str(ctx.get("tenant_id") or "")
    user_id = str(ctx.get("user_id") or "")
    if not tenant_id or not user_id:
        return
    prompt = max(0, int(prompt or 0))
    completion = max(0, int(completion or 0))
    total = max(0, int(total or (prompt + completion)))
    if not total:
        return
    _init()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        limit = int(ctx.get("monthly_tokens") or 0)
        if key_id and limit > 0:
            row = conn.execute(
                "SELECT COALESCE(SUM(total),0) AS used FROM usage_events WHERE key_id=? AND month=?",
                (key_id, _month()),
            ).fetchone()
            used = int(row["used"] if row else 0)
            if used + total > limit:
                raise EnterpriseQuotaExceeded(
                    f"这个 API Key 本月额度不足：已用 {used:,}，本次 {total:,}，额度 {limit:,}。"
                )
        conn.execute(
            "INSERT INTO usage_events(tenant_id,user_id,key_id,month,model,provider,prompt,completion,total,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (tenant_id, user_id, key_id, _month(), model[:200], provider[:80],
             prompt, completion, total, _now()),
        )


def usage_summary(tenant_id: str, *, month: str = "", user_id: str = "", key_id: str = "") -> dict[str, Any]:
    _init()
    month = month or _month()
    where = ["tenant_id=?", "month=?"]
    args: list[Any] = [tenant_id, month]
    if user_id:
        where.append("user_id=?")
        args.append(user_id)
    if key_id:
        where.append("key_id=?")
        args.append(key_id)
    clause = " AND ".join(where)
    with _connect() as conn:
        row = conn.execute(
            f"SELECT COALESCE(SUM(prompt),0) AS prompt,COALESCE(SUM(completion),0) AS completion,"
            f"COALESCE(SUM(total),0) AS total,COUNT(*) AS calls FROM usage_events WHERE {clause}",
            args,
        ).fetchone()
        models = [dict(r) for r in conn.execute(
            f"SELECT provider,model,SUM(total) AS total,COUNT(*) AS calls FROM usage_events "
            f"WHERE {clause} GROUP BY provider,model ORDER BY total DESC LIMIT 50", args)]
    return {"month": month, "prompt": int(row["prompt"]), "completion": int(row["completion"]),
            "total": int(row["total"]), "calls": int(row["calls"]),
            "by_model": models, "source": "enterprise_ledger"}


def audit(action: str, *, tenant_id: str = "", user_id: str = "", target: str = "",
          detail: str = "", peer: str = "") -> None:
    try:
        _init()
        with _connect() as conn:
            conn.execute(
                "INSERT INTO audit_events(tenant_id,user_id,action,target,detail,peer,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (tenant_id, user_id, action[:120], target[:200], detail[:500], peer[:120], _now()),
            )
    except Exception as exc:  # noqa: BLE001 - 审计失败不能反向打断业务
        log.warning("写入企业审计失败：%s", exc)


def list_audit(tenant_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    _init()
    with _connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id,tenant_id,user_id,action,target,detail,peer,created_at "
            "FROM audit_events WHERE tenant_id=? ORDER BY id DESC LIMIT ?",
            (tenant_id, max(1, min(1000, int(limit)))),
        )]


def import_billing(tenant_id: str, provider: str, month: str, total_tokens: int,
                   amount_usd: float = 0.0, source: str = "manual") -> dict[str, Any]:
    """导入供应商账单行，和本机账本对账。

    真实供应商 API 同步需要各家的组织管理员 Key，且接口按厂商变化；
    这里把「账单行」作为稳定接口，先保证对账口径可落地。
    """
    _init()
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO billing_imports(tenant_id,provider,month,total_tokens,amount_usd,source,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (tenant_id, provider[:80], month[:7], max(0, int(total_tokens)),
             max(0.0, float(amount_usd or 0)), source[:80], _now()),
        )
    return reconcile_billing(tenant_id, provider, month)


def reconcile_billing(tenant_id: str, provider: str, month: str) -> dict[str, Any]:
    _init()
    with _connect() as conn:
        billed = conn.execute(
            "SELECT COALESCE(SUM(total_tokens),0) AS tokens,COALESCE(SUM(amount_usd),0) AS amount "
            "FROM billing_imports WHERE tenant_id=? AND provider=? AND month=?",
            (tenant_id, provider, month),
        ).fetchone()
        local = conn.execute(
            "SELECT COALESCE(SUM(total),0) AS tokens FROM usage_events "
            "WHERE tenant_id=? AND provider=? AND month=?",
            (tenant_id, provider, month),
        ).fetchone()
    bt = int(billed["tokens"] if billed else 0)
    lt = int(local["tokens"] if local else 0)
    diff = lt - bt
    return {"month": month, "provider": provider, "billed_tokens": bt,
            "local_tokens": lt, "diff_tokens": diff,
            "diff_percent": round((diff / bt * 100.0), 2) if bt else 0.0,
            "amount_usd": round(float(billed["amount"] if billed else 0), 4)}


__all__ = [
    "EnterpriseError", "EnterpriseQuotaExceeded", "allowed", "audit", "bootstrap",
    "check_key_quota", "create_key", "create_tenant", "create_user", "enabled",
    "import_billing", "key_used", "list_audit", "list_keys", "list_tenants",
    "list_users", "reconcile_billing", "record_usage", "resolve_key", "revoke_key",
    "trusted_sso", "usage_summary",
]
