"""量一遍服务端与界面接口的耗时，改之前改之后各跑一次。

量三件事，都能落到具体数字上：

1. **冷启动**：起进程到 `/health` 返回 200 用了多久（双击启动就是这个体感）。
2. **接口耗时**：界面真的会调的那些 endpoint，各跑 N 次取 p50 / p95。
3. **事件流一跳**：`/api/bot/feed` 每次 tick 都要算一遍团队状态，这是常驻开销。

用法：
    python 脚本/性能基线.py                    # 打本机 8848
    python 脚本/性能基线.py --json out.json --label 改前
    python 脚本/性能基线.py --startup          # 顺带量一次冷启动（会另起一个服务）
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8848"

#: 界面首屏与常用页会调的接口。挑了不依赖模型、不写盘的那些，重复跑没有副作用。
HOT = [
    ("state", None),
    ("schedules", None),
    ("engine-plugins-list", None),
    ("engine-model-catalog", None),
    ("engine-classic-sessions", None),
    ("engine-settings-list", None),
    ("memory-view", None),
    ("diagnostics-log", None),
]


def rpc(endpoint: str, payload=None, timeout: float = 60.0) -> float:
    body = json.dumps({"endpoint": endpoint, "payload": payload}).encode()
    req = urllib.request.Request(
        BASE + "/api/bot", data=body,
        headers={"content-type": "application/json"}, method="POST")
    started = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()
    return (time.perf_counter() - started) * 1000


def get(path: str, timeout: float = 30.0) -> tuple[float, int]:
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as resp:
            resp.read(4096)
            return (time.perf_counter() - started) * 1000, resp.status
    except urllib.error.HTTPError as exc:
        return (time.perf_counter() - started) * 1000, exc.code


def measure_startup() -> float:
    """另起一个服务，量到 /health 200 为止；量完关掉。"""
    # 启动脚本不接 --port，所以只能占 8848：量冷启动之前必须先停掉在跑的服务。
    port_probe = BASE + "/health"
    proc = subprocess.Popen(
        [sys.executable, "启动.py", "--server", "--no-desktop-launcher"],
        cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    started = time.perf_counter()
    try:
        while time.perf_counter() - started < 120:
            try:
                with urllib.request.urlopen(port_probe, timeout=1) as resp:
                    if resp.status == 200:
                        return (time.perf_counter() - started) * 1000
            except Exception:  # noqa: BLE001 - 还没起来
                time.sleep(0.3)
        return -1.0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    ap.add_argument("--label", default="")
    ap.add_argument("--rounds", type=int, default=15)
    ap.add_argument("--startup", action="store_true", help="顺带量冷启动（8848 必须先空着）")
    args = ap.parse_args()

    report: dict = {"label": args.label, "rounds": args.rounds, "hot": {}, "static": {}}

    if args.startup:
        report["startup_ms"] = round(measure_startup(), 1)
        print(f"冷启动：{report['startup_ms']:.0f} ms")

    for endpoint, payload in HOT:
        samples = [rpc(endpoint, payload) for _ in range(args.rounds)]
        report["hot"][endpoint] = {
            "p50": round(statistics.median(samples), 1),
            "p95": round(sorted(samples)[max(0, int(len(samples) * 0.95) - 1)], 1),
            "max": round(max(samples), 1),
        }
        row = report["hot"][endpoint]
        print(f"{endpoint:<26} p50 {row['p50']:>7.1f}  p95 {row['p95']:>7.1f}  max {row['max']:>7.1f} ms")

    for path in ("/", "/api/ui-plugins/manifest", "/assets/index-CsT7V05B.js"):
        samples = [get(path) for _ in range(5)]
        ok = all(status == 200 for _, status in samples)
        report["static"][path] = {
            "p50": round(statistics.median([ms for ms, _ in samples]), 1),
            "ok": ok,
        }
        print(f"{path:<26} p50 {report['static'][path]['p50']:>7.1f} ms  {'200' if ok else '非 200'}")

    # 事件流：连上后读第一帧，看一次 tick 要多久
    try:
        started = time.perf_counter()
        req = urllib.request.Request(BASE + "/api/bot/feed", headers={"accept": "text/event-stream"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.readline()
            resp.readline()
        report["feed_first_frame_ms"] = round((time.perf_counter() - started) * 1000, 1)
        print(f"feed 首帧：{report['feed_first_frame_ms']:.0f} ms")
    except Exception as exc:  # noqa: BLE001
        report["feed_first_frame_ms"] = -1
        print("feed 首帧：失败", exc)

    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"明细：{args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
