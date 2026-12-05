"""权限体检 —— 告诉你「哪几项该勾」，不用一个一个打勾

## 用户提的方案与我的调整

用户原话：
> 数据包自测，你这边是拿文字一个一个去筛的，有毒吧？
> 你就不能够默认问一遍 Agent，哪些是要打勾，哪些不能打勾，
> 这样打包的不就更准确了吗？耗个几万 token 能保证数据更完整。

**方向是对的**（人工勾选确实低效），但「问 Agent」这个做法有问题：

1. **贵且慢**：每次打包都调一次模型，几万 token 换一份勾选列表
2. **不可复现**：同样的数据，问两次可能给两个答案
3. **可能漏**：模型只看到文本，看不到真实调用记录
4. **给错建议**：模型可能把「删文件」也说成可以不勾 —— 那就危险了

**更好的做法：用真实调用记录算。**

这个系统本来就有审计日志（`security.py: audit_append`），
记着每次动作是什么、被拦了没、用了几次。
拿它做统计，比问模型**更准、更快、零成本、可复现**。

## 建议算法

对每个「受控档」动作：
- 7 天内调用次数 = 0 → 建议**免掉**（你根本不用它）
- 调用过但每次都立刻确认 → 建议**免掉**（拦你没意义）
- 调用过，且确认后经常被拦/放弃 → 建议**保留**（它在拦真问题）
- 从没调用过 → 建议**保留**（保守）

关键是最后一条：**不因为「没用过」就建议放开** ——
没用过可能只是还没遇到，不等于不需要。

## 「永远免不了」那档不参与建议

删除、命令、杀进程 —— 不管统计怎么说都得问。
**这不是建议问题，是设计决定。**
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .config import ROOT, get_config
from .logging_setup import get_logger
from .security import ACTION_RISK_TAGS, ALWAYS_CONFIRM

log = get_logger("permcheck")

#: 审计日志落盘位置
AUDIT_FILE = ROOT / "数据" / "权限使用.jsonl"

#: 统计窗口（天）
WINDOW_DAYS = 7


def _audit_path() -> Path:
    return AUDIT_FILE


def record_use(action: str, params: dict, status: str) -> None:
    """把一次动作记到审计文件里。

    为什么要有这个：内存里的 audit 进程一重启就没了，
    而「你上周到底用了哪些功能」这个问题要跨会话才答得出来。

    追加写一行 JSON（JSONL）—— 那种格式崩溃了最多丢最后一行，
    不会像单个 JSON 文件那样整个坏掉。
    """
    if not action:
        return
    try:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": time.time(),
            "action": str(action)[:60],
            "params": {k: str(v)[:200] for k, v in (params or {}).items()},
            "status": str(status)[:20],
        }
        with _audit_path().open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as exc:
        # >> 记审计失败不该影响主流程 <<
        # 但也不能完全静默 —— 那就成了「统计一直不准却没人知道」。
        log.warning("权限使用记录写不了：%s", exc)


def _read_recent(days: int = WINDOW_DAYS) -> list[dict[str, Any]]:
    """读最近 N 天的记录。

    坏行直接跳过 —— 日志文件被手改过、被别的程序截断过都很常见，
    读到一行坏的就整个放弃，那这份统计就永远出不来。
    """
    p = _audit_path()
    if not p.is_file():
        return []
    since = time.time() - days * 86400
    out: list[dict[str, Any]] = []
    bad = 0
    try:
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                if isinstance(row, dict) and float(row.get("ts") or 0) >= since:
                    out.append(row)
    except OSError as exc:
        log.warning("读权限使用记录失败：%s", exc)
        return []
    if bad:
        log.info("权限使用记录里有 %d 行读不了（已跳过）", bad)
    return out


#: 测试注入点：设成非 None 时用它代替配置里的 confirm_actions。
#:
#: 为什么要这个开关：`suggest()` 的判据是「动作在不在受控档里」，
#: 而受控档来自配置。配置按用户要求清空之后，
#: **所有动作都是 already_free** —— 建议算法里
#: 「反复放行→建议免」「被拦过→建议留」这两条判据一个都测不到。
#:
#: 以前测试直接调真实配置，于是三条断言退化���
#: 「already_free 是不是等于 relax」这种无意义比较，测了个寂寞。
#: 有了这个开关，测试可以显式造出受控档，**真正验那条判据**。
#:
#: 只给测试用；生产路径永远是 None（读真实配置）。
_TEST_CURRENT: list[str] | None = None


def suggest() -> dict[str, Any]:
    """算出建议。返回给界面直接渲染。"""
    if _TEST_CURRENT is not None:
        current = set(_TEST_CURRENT)
    else:
        cfg = get_config()
        current = set(cfg.security.confirm_actions)
    rows = _read_recent()

    # 统计：每个动作调用几次、被确认了几次、被拦/放弃几次
    used: dict[str, dict[str, int]] = {}
    for r in rows:
        a = str(r.get("action") or "")
        if not a:
            continue
        d = used.setdefault(a, {"n": 0, "confirmed": 0, "blocked": 0})
        d["n"] += 1
        st = str(r.get("status") or "")
        if st == "confirmed":
            d["confirmed"] += 1
        elif st in ("blocked", "denied", "expired"):
            d["blocked"] += 1

    # 可建议的 = 受控档减掉「永远免不了」
    soft = sorted(set(ACTION_RISK_TAGS) - set(ALWAYS_CONFIRM))

    items: list[dict[str, Any]] = []
    n_relax = 0
    n_keep = 0
    for a in soft:
        d = used.get(a, {"n": 0, "confirmed": 0, "blocked": 0})
        n = d["n"]
        if a not in current:
            verdict = "already_free"
            why = "已经不问了"
        elif n == 0:
            verdict = "keep"
            why = f"{WINDOW_DAYS} 天内没用过 —— 先保留，用到了再说"
        elif d["blocked"] >= 1 and d["confirmed"] <= d["blocked"]:
            verdict = "keep"
            why = f"用过 {n} 次，确认后有 {d['blocked']} 次被拦下或放弃 —— 它在拦真问题"
        else:
            verdict = "relax"
            why = f"用过 {n} 次，确认后都放行了 —— 拦它没意义"
            n_relax += 1
        if verdict == "keep":
            n_keep += 1
        items.append({
            "action": a,
            "uses": n,
            "confirmed": d["confirmed"],
            "blocked": d["blocked"],
            "verdict": verdict,
            "why": why,
            "current": a in current,
        })

    return {
        "ok": True,
        "window_days": WINDOW_DAYS,
        "sample": len(rows),
        "items": items,
        "n_relax": n_relax,
        "n_keep": n_keep,
        "always": sorted(ALWAYS_CONFIRM),
        "summary": (
            f"看了最近 {WINDOW_DAYS} 天的 {len(rows)} 条记录："
            f"建议免掉确认 {n_relax} 项，建议保留 {n_keep} 项。"
            if rows else
            f"还没有使用记录（{WINDOW_DAYS} 天内）。"
            f"先按默认来，用一段时间这里会给建议。"
        ),
    }


def apply_suggestions() -> dict[str, Any]:
    """采纳建议：把「建议免掉」的移出确认清单。

    **永远免不了那档不在建议范围内** —— 无论统计说什么都保留。
    这是设计决定，不是建议。
    """
    s = suggest()
    cfg = get_config()
    current = list(cfg.security.confirm_actions)
    keep = [a for a in current
            if a in ALWAYS_CONFIRM
            or a not in {i["action"] for i in s["items"] if i["verdict"] == "relax"}]
    # 硬底线那档必须留着 —— 哪怕配置里被误删了
    for a in ALWAYS_CONFIRM:
        if a in current and a not in keep:
            keep.append(a)
    try:
        cfg.security.confirm_actions = keep
        cfg.save()
    except Exception as exc:  # noqa: BLE001
        log.error("采纳权限建议失败：%s", exc)
        return {"ok": False, "message": f"保存失败：{exc}"}
    log.info("已采纳权限建议：确认项 %d → %d", len(current), len(keep))
    return {"ok": True, "before": len(current), "after": len(keep),
            "message": f"已采纳：确认项 {len(current)} → {len(keep)}"}


__all__ = ["AUDIT_FILE", "WINDOW_DAYS", "apply_suggestions", "record_use", "suggest"]