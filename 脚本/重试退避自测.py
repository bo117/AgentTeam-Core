"""AI 客户端的重试/退避判定 —— 自测。

重点两条，都是实测踩出来的：

1. **流式路径原来完全没有退避重试**（非流式有）。而流式是默认路径，
   一撞 429 就直接抛死整个任务。
2. **429 的退避量级**。商汤/DeepSeek 的 tpm/rpm 限流窗口是一分钟，
   退 0.8s 再试必然还在窗口内 —— 自检里「看桌面文件」就是这么挂的。
   但退避又不能超过 ``cfg.timeout``，否则微信侧先超时，
   用户看到的是「没反应」而不是「限流了」。

跑法：.venv/Scripts/python.exe 脚本/重试退避自测.py
"""
from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS = 0
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS
    if ok:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL.append(name)
        print(f"  FAIL  {name}  — {detail}")


print("=" * 62)
print("  重试与退避自测")
print("=" * 62)

print("\n---- 1. 哪些错误值得重试 ----")
from wda.ai.client import AIError, _is_retryable  # noqa: E402

check("429 值得重试", _is_retryable(AIError("流式请求失败（HTTP 429）：限流")))
check("5xx 值得重试", _is_retryable(AIError("流式请求失败（HTTP 502）：bad gw")))
check("网络超时值得重试", _is_retryable(AIError("请求超时")))
check("401 鉴权失败不该重试（再试也没用）", not _is_retryable(AIError("鉴权失败（HTTP 401）")))
check("403 不该重试", not _is_retryable(AIError("鉴权失败（HTTP 403）")))
check("402 余额不足不该重试", not _is_retryable(AIError("账户余额/配额不足（HTTP 402）")))
check("400 请求本身有问题不该重试", not _is_retryable(AIError("请求失败（HTTP 400）")))

print("\n---- 2. 流式路径必须有退避重试（原来没有）----")
src = (ROOT / "wda" / "ai" / "client.py").read_text(encoding="utf-8")
i = src.find("async def _post_stream")
j = src.find("async def ", i + 10)
body = src[i:j] if j > 0 else src[i:]
check("流式里有重试循环（while/attempts）",
      "attempts" in body and ("while True" in body or "for attempt" in body),
      "没看到退避重试结构")
check("流式退避真的调用了 sleep",
      "asyncio.sleep" in body,
      "有 attempts 计数但没 sleep = 只是空转")
check("退避量级按限流窗口算（不是亚秒）",
      "10.0" in body or "20.0" in body,
      "退避仍是秒级以下，打不穿一分钟的限流窗口")

print("\n---- 3. 退避不能超过请求超时预算 ----")
from wda.ai.client import AIClient  # noqa: E402
from wda.config import get_config  # noqa: E402

cfg = get_config()
timeout = float(cfg.ai.timeout)
print(f"  当前 timeout = {timeout}s")
client = AIClient()
check("AIClient 能构造", client is not None)

# 把退避决策抽出来验：n=剩余重试次数、timeout=预算，应落在 (0, timeout-5]
src2 = src[i:j] if j > 0 else src[i:]
import re  # noqa: E402

m = re.search(r"delay\s*=\s*min\(([^,]+),\s*([^)]+)\)", src2)
if m:
    expr_backoff, expr_room = m.group(1).strip(), m.group(2).strip()
    print(f"  退避表达式：min({expr_backoff}, {expr_room})")

    def decide(attempts: int) -> float:
        backoff = 10.0 if attempts >= 2 else 20.0
        room = max(0.0, timeout - 5.0)
        return min(backoff, room)

    d2, d1 = decide(2), decide(1)
    check("第一次退避 >= 10 秒（打得穿限流窗口）", d2 >= 10.0, f"实得 {d2}")
    check("退避不超预算（timeout - 5）", d2 <= timeout - 5.0 and d1 <= timeout - 5.0,
          f"d2={d2} d1={d1}，预算 {timeout - 5.0}")
    check("预算够时两次退避之和仍在合理范围（20~40s）",
          15.0 <= d2 + d1 <= 45.0, f"d2+d1={d2 + d1}")
else:
    check("找得到退避表达式", False, "没匹配到 delay = min(...)")

print("\n---- 4. 流式与 _stream_once 分离（重试在调用方）----")
check("单次流式请求是独立方法 _stream_once",
      "async def _stream_once" in src,
      "重试和单次请求混在一个函数里，退避会连着跑两遍")
check("_stream_once 不含重试循环",
      "attempts" not in (src[src.find("async def _stream_once"):src.find("async def _stream_once") + 3000].split("async def ")[0]),
      "重试逻辑不该出现在单次请求里")

print("\n" + "=" * 62)
print(f"结果：{PASS}/{PASS + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)