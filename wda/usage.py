"""按自然月持久化的 token 用量账本。

为什么不能只用内存里的 ``AIClient.usage_total``
------------------------------------------------
那个数只活在一个进程里。桌面版一重启就归零，企业部署滚动发布也会归零，
而套餐额度、月度账单、超额拦截都要求「这个月已经用了多少」跨重启成立。

这里只做一件事：把每次成功调用的 prompt / completion / total 记到一个
按月分桶的 JSON 账本里，并在调用前检查套餐额度。它不是供应商账单，
是**本机自己的用量账本**；两者口径不同，界面和报错都必须说清楚。
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import DATA_DIR
from .logging_setup import get_logger

log = get_logger("usage")

#: 只保留最近 13 个月，够做同比/环比，又不会无限长。
_KEEP_MONTHS = 13
_LOCK = threading.RLock()


class QuotaExceeded(RuntimeError):
    """本月套餐额度已经用完。"""


def _ledger_path() -> Path:
    return DATA_DIR / "用量" / "usage.json"


def month_key(when: datetime | None = None) -> str:
    """计费月按 UTC 算，避免部署在不同时区时月初对不上。"""
    return (when or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m")


def _empty_month() -> dict[str, Any]:
    return {
        "prompt": 0,
        "completion": 0,
        "total": 0,
        "calls": 0,
        "by_model": {},
        "updated_at": "",
    }


def _load() -> dict[str, Any]:
    path = _ledger_path()
    if not path.is_file():
        return {"version": 1, "months": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # 账本坏了不能把整个程序拖死；留一份坏文件，下一次写入重建。
        bad = path.with_suffix(path.suffix + f".bad-{int(time.time())}")
        try:
            path.replace(bad)
        except OSError:
            pass
        log.warning("用量账本读取失败，已隔离到 %s：%s", bad, exc)
        return {"version": 1, "months": {}}
    if not isinstance(raw, dict) or not isinstance(raw.get("months"), dict):
        return {"version": 1, "months": {}}
    return raw


def _save(data: dict[str, Any]) -> None:
    path = _ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _quota() -> int:
    try:
        from .config import get_config

        return max(0, int(getattr(get_config().plan, "monthly_tokens", 0) or 0))
    except Exception:  # noqa: BLE001 - 额度读不到时按「不限」处理，别把调用卡死
        return 0


def record_usage(
    *,
    prompt: int = 0,
    completion: int = 0,
    total: int = 0,
    model: str = "",
    provider: str = "",
) -> dict[str, Any]:
    """记一次成功调用。失败只记日志，绝不反向影响这次对话。"""
    prompt = max(0, int(prompt or 0))
    completion = max(0, int(completion or 0))
    total = max(0, int(total or (prompt + completion)))
    if not (prompt or completion or total):
        return snapshot()

    with _LOCK:
        data = _load()
        months = data.setdefault("months", {})
        month = month_key()
        bucket = months.get(month)
        if not isinstance(bucket, dict):
            bucket = _empty_month()
            months[month] = bucket
        bucket["prompt"] = int(bucket.get("prompt", 0)) + prompt
        bucket["completion"] = int(bucket.get("completion", 0)) + completion
        bucket["total"] = int(bucket.get("total", 0)) + total
        bucket["calls"] = int(bucket.get("calls", 0)) + 1
        bucket["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

        key = "/".join(part for part in (provider.strip(), model.strip()) if part)
        if key:
            by_model = bucket.setdefault("by_model", {})
            item = by_model.get(key)
            if not isinstance(item, dict):
                item = {"prompt": 0, "completion": 0, "total": 0, "calls": 0}
                by_model[key] = item
            item["prompt"] = int(item.get("prompt", 0)) + prompt
            item["completion"] = int(item.get("completion", 0)) + completion
            item["total"] = int(item.get("total", 0)) + total
            item["calls"] = int(item.get("calls", 0)) + 1

        # 只留最近 N 个月，按字符串月份排序即可。
        for old in sorted(months)[:-_KEEP_MONTHS]:
            months.pop(old, None)
        _save(data)
        result = _snapshot_locked(data, month)

    # 企业请求同时写租户账本。它和本机账本是两套口径，不能只记一边。
    try:
        from .identity import current_enterprise

        enterprise_ctx = current_enterprise()
        if enterprise_ctx:
            from .enterprise import record_usage as _record_enterprise

            _record_enterprise(
                enterprise_ctx,
                prompt=prompt,
                completion=completion,
                total=total,
                model=model,
                provider=provider,
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("企业用量记账失败（不影响本次回复）：%s", exc)
    return result


def _snapshot_locked(data: dict[str, Any], month: str) -> dict[str, Any]:
    bucket = data.get("months", {}).get(month) or _empty_month()
    used = int(bucket.get("total", 0))
    quota = _quota()
    remaining = max(0, quota - used) if quota else 0
    percent = (used / quota * 100.0) if quota else 0.0
    return {
        "month": month,
        "used": used,
        "quota": quota,
        "remaining": remaining,
        "percent": round(min(100.0, percent), 2),
        "prompt": int(bucket.get("prompt", 0)),
        "completion": int(bucket.get("completion", 0)),
        "calls": int(bucket.get("calls", 0)),
        "by_model": dict(bucket.get("by_model") or {}),
        "updated_at": str(bucket.get("updated_at") or ""),
        "source": "local_ledger",
    }


def snapshot(month: str | None = None) -> dict[str, Any]:
    """返回某个月的本机账本快照。默认当月。"""
    with _LOCK:
        data = _load()
        return _snapshot_locked(data, month or month_key())


def check_quota() -> None:
    """调用前检查。额度为 0 = 不限制；用完则抛 QuotaExceeded。

    企业 API Key 请求优先看 Key 自己的月度额度；普通桌面请求看
    ``plan.monthly_tokens``。两套账本口径分开，避免把租户额度算进个人套餐。
    """
    try:
        from .identity import current_enterprise

        enterprise_ctx = current_enterprise()
    except Exception:  # noqa: BLE001
        enterprise_ctx = None
    if enterprise_ctx:
        try:
            from .enterprise import EnterpriseQuotaExceeded, check_key_quota

            check_key_quota(enterprise_ctx)
            return
        except EnterpriseQuotaExceeded as exc:
            raise QuotaExceeded(str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - 企业账本异常时不要误伤普通调用
            log.warning("企业额度检查失败，按不限处理：%s", exc)
            return

    quota = _quota()
    if quota <= 0:
        return
    used = snapshot()["used"]
    if used >= quota:
        raise QuotaExceeded(
            f"本月套餐 token 已用完：已用 {used:,} / 额度 {quota:,}。"
            "请在 配置/配置.yaml 的 plan.monthly_tokens 调整额度，或等下月重置。"
        )


def reset_month(month: str | None = None) -> dict[str, Any]:
    """清空某个月账本。给管理接口/测试用，不暴露给普通对话。"""
    target = month or month_key()
    with _LOCK:
        data = _load()
        data.setdefault("months", {}).pop(target, None)
        _save(data)
        return _snapshot_locked(data, target)


__all__ = [
    "QuotaExceeded",
    "check_quota",
    "month_key",
    "record_usage",
    "reset_month",
    "snapshot",
]
