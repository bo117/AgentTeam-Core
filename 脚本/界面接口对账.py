"""界面调用的接口，在内核里到底落到哪儿 —— 逐条实调，分三类记下来。

为什么要单独一个脚本
--------------------
`脚本/界面接口自测.py` 在进程内直接调 `dispatch`，只能证明「处理器表里有这个名字」。
它证明不了两件事：

1. HTTP 这一层通不通（鉴权、Body 上限、路由表）。
2. **缺的接口是怎么回答的。** 以前缺的也回 `bot/refused`「这个功能已关闭」，
   于是「没做」和「关闭」在测试里长一个样，129 条全绿，界面点下去全是死按钮。

所以这里走真实 HTTP，并把回答分成：

    ok           真实现，空参数也能答
    需要参数      处理器在，只是空参数不合法（这是正常的）
    未实现        内核没有这个能力，回答里必须带原因
    失败          HTTP 错、网络错、返回格式不对

只要出现「失败」，或者「未实现」但没给原因，就判不通过。

用法：
    python 脚本/界面接口对账.py                 # 打本机 8848，打印汇总
    python 脚本/界面接口对账.py --json out.json # 顺带存一份明细
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

#: 会开进程、动网络、弹窗、写密钥或写盘的分支，不做空参数实调。
#: 名单和 `脚本/界面接口自测.py` 保持一致 —— 两处不一样，等于给自己留后门。
SKIP = {
    "terminal-open", "terminal-input", "terminal-close",
    "folder-pick", "connector-connect", "plugins-install",
    "provider-save", "provider-key", "secret-set", "create-bot",
    "library-refresh", "library-space", "library-import-start",
    "library-import-chunk", "library-import-finish", "library-import-abort",
    "library-memory-build",
    "engine-presets-default",
}


def endpoints() -> list[str]:
    found: set[str] = set()
    for folder in (ROOT / "ui" / "client", ROOT / "ui" / "src"):
        for path in folder.rglob("*.js"):
            text = path.read_text(encoding="utf-8", errors="replace")
            found.update(re.findall(r"""call\(\s*['"]([a-z0-9-]+)['"]""", text))
    return sorted(found)


def probe(base: str, endpoint: str, timeout: float = 20.0) -> tuple[str, str]:
    body = json.dumps({"endpoint": endpoint, "payload": None}).encode()
    req = urllib.request.Request(
        base.rstrip("/") + "/api/bot",
        data=body,
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return "失败", f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return "失败", f"NETWORK {exc}"
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return "失败", "返回的不是 JSON"
    if data.get("ok"):
        return "ok", ""
    error = data.get("error") or {}
    code = str(error.get("code") or "")
    message = str(error.get("message") or "")
    if code == "bot/not-implemented":
        return "未实现", message
    if code:
        return "需要参数", f"{code}: {message}"[:120]
    return "失败", "既没有 ok 也没有 error"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8848")
    ap.add_argument("--json", default="")
    args = ap.parse_args()

    names = endpoints()
    rows = []
    for name in names:
        if name in SKIP:
            rows.append({"endpoint": name, "status": "跳过", "detail": "名单内，不实调"})
            continue
        status, detail = probe(args.base, name)
        rows.append({"endpoint": name, "status": status, "detail": detail})

    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1

    print(f"界面调用 {len(names)} 个接口")
    for status in ("ok", "需要参数", "未实现", "跳过", "失败"):
        if counts.get(status):
            print(f"  {status}: {counts[status]}")

    gaps = [row for row in rows if row["status"] == "未实现"]
    if gaps:
        print("\n未实现（按原因归类）：")
        seen: dict[str, list[str]] = {}
        for row in gaps:
            reason = row["detail"].split("（接口：")[0]
            seen.setdefault(reason, []).append(row["endpoint"])
        for reason, items in sorted(seen.items(), key=lambda kv: -len(kv[1])):
            print(f"  {len(items):>2} 个 · {reason[:88]}")
            print(f"       {', '.join(items[:8])}{' …' if len(items) > 8 else ''}")

    broken = [row for row in rows if row["status"] == "失败"]
    if broken:
        print("\n失败：")
        for row in broken:
            print(f"  {row['endpoint']:<28} {row['detail'][:90]}")

    missing_reason = [row for row in gaps if not row["detail"].strip()]
    if missing_reason:
        print("\n这些未实现没有给原因：", ", ".join(row["endpoint"] for row in missing_reason))

    if args.json:
        Path(args.json).write_text(json.dumps({"counts": counts, "rows": rows},
                                              ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n明细：{args.json}")

    return 0 if not broken and not missing_reason else 1


if __name__ == "__main__":
    raise SystemExit(main())
