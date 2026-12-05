# -*- coding: utf-8 -*-
"""推理模型预算与截断标记自测。

这条故障链值得单独一套自测，因为它**每一种表现都是「没有报错」**：

  1. glm-5.2 是推理模型，思考（reasoning_content）也算进 max_tokens
  2. 预算给小了 → 698/700 个 token 花在思考上
  3. 正文只吐出 2 个字符（"**"）
  4. finish_reason 明确是 "length"，但旧代码只在「没拿到 finish_reason」时
     才标截断 → truncated=False
  5. 上层看到「内容非空 + 无异常 + 未截断」→ 把「**」当成完整回答

结果：**请求成功、内容报废、全链路零告警**。
用户看到的是「Agent 说了一句两个字的废话」，或者下游 JSON 解析失败。

跑法：
  .venv/Scripts/python.exe 脚本/推理模型预算自测.py
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from wda.ai.client import _REASONING_TOKEN_FLOOR, AIClient  # noqa: E402
from wda.ai.model_profile import profile_for  # noqa: E402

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


# ------------------------------------------------------------------ 假 SSE


class _FakeResponse:
    def __init__(self, lines: list[str]) -> None:
        self.status_code = 200
        self._lines = lines

    async def aread(self) -> bytes:
        return b""

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None


class _FakeClient:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    def stream(self, method, url, json=None, timeout=None):  # noqa: A002 - 对齐 httpx 签名
        # `timeout` 是真参数，不是装饰：流式的单次读超时由它带进来，
        # 原来这里没接，客户端一加就 TypeError。
        self.last_timeout = timeout
        return _FakeResponse(self._lines)


def sse(chunks: list[dict], *, finish: str = "stop", usage: dict | None = None) -> list[str]:
    """造一段符合 OpenAI 流式格式的 SSE 行。"""
    lines: list[str] = []
    for c in chunks:
        lines.append("data: " + json.dumps(c, ensure_ascii=False))
    tail: dict = {
        "choices": [{"delta": {}, "finish_reason": finish}],
    }
    if usage:
        tail["usage"] = usage
    lines.append("data: " + json.dumps(tail, ensure_ascii=False))
    lines.append("data: [DONE]")
    return lines


def main() -> int:
    print("=" * 68)
    print("推理模型预算与截断标记自测")
    print("=" * 68)

    # ---------------- 一、推理模型要认得出来 ----------------
    print("\n[1] 推理模型识别：认识的要标上，认识的不算能力")
    for model in ("glm-5.2", "glm-4.5", "o3-mini", "deepseek-reasoner", "qwen3-32b"):
        p = profile_for(model)
        check(f"{model} 标为推理优先", p.reasoning_heavy is True,
              f"reasoning_heavy={p.reasoning_heavy}")
    for model in ("deepseek-chat", "gpt-4o", "SenseChat-5", "kimi-k2"):
        p = profile_for(model)
        check(f"{model} 不误标为推理模型", p.reasoning_heavy is False,
              f"reasoning_heavy={p.reasoning_heavy}")

    # ---------------- 二、预算下限真的被抬起来 ----------------
    print("\n[2] 预算下限：推理模型的小预算必须被抬到下限")
    captured: dict = {}

    async def fake_stream(self, payload, on_reasoning=None, profile=None):
        captured["payload"] = payload
        captured["profile"] = profile
        return ({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                 "model": payload.get("model"), "usage": {}}, {})

    orig_stream = AIClient._post_stream
    AIClient._post_stream = fake_stream
    try:
        async def ask(model: str, max_tokens: int | None):
            c = AIClient()
            c._stream_ok = True
            await c.chat([{"role": "user", "content": "hi"}], model=model,
                         max_tokens=max_tokens, allow_offline=False)
            return captured["payload"]

        payload = asyncio.run(ask("glm-5.2", 700))
        got = payload.get("max_tokens") or payload.get("max_completion_tokens")
        check(f"glm-5.2 的 700 被抬到 {_REASONING_TOKEN_FLOOR}", got == _REASONING_TOKEN_FLOOR,
              f"实际 {got}")

        payload = asyncio.run(ask("deepseek-chat", 700))
        got = payload.get("max_tokens") or payload.get("max_completion_tokens")
        check("非推理模型不被动预算", got == 700, f"实际 {got}")

        payload = asyncio.run(ask("glm-5.2", 8000))
        got = payload.get("max_tokens") or payload.get("max_completion_tokens")
        check("用户给了更大预算时不上调也不下调", got == 8000, f"实际 {got}")
    finally:
        AIClient._post_stream = orig_stream

    # ---------------- 三、finish_reason=length 必须标截断 ----------------
    print("\n[3] 截断标记：finish_reason=length 不许当成正常结束")
    client = AIClient()
    payload = {"model": "glm-5.2", "stream": True}

    # 3a 只有两个字符正文 + length（实测原样复现）
    lines = sse(
        [{"choices": [{"delta": {"role": "assistant"}}]},
         {"choices": [{"delta": {"reasoning_content": "我在想很久很久"}}]},
         {"choices": [{"delta": {"content": "**"}}]}],
        finish="length",
        usage={"completion_tokens": 700, "total_tokens": 780,
               "completion_tokens_details": {"reasoning_tokens": 698}},
    )
    data, _ = asyncio.run(
        client._stream_once(_FakeClient(lines), "http://x", payload, None, time.perf_counter(), profile_for("glm-5.2"))
    )
    check("length 被标成截断", data.get("_truncated") is True, str(data.get("_truncated")))
    reason = str(data.get("_trunc_reason") or "")
    check("截断原因提到 max_tokens", "max_tokens" in reason, reason[:100])
    check("截断原因带上正文长度", "2" in reason, reason[:100])
    check("finish_reason 保持 length",
          data["choices"][0]["finish_reason"] == "length",
          str(data["choices"][0]["finish_reason"]))

    # 3b 正常结束不许误标
    lines = sse(
        [{"choices": [{"delta": {"content": "这是一段完整的回答，长度足够。"}}]}],
        finish="stop",
        usage={"completion_tokens": 20, "total_tokens": 50},
    )
    data, _ = asyncio.run(
        client._stream_once(_FakeClient(lines), "http://x", payload, None, time.perf_counter(), profile_for("glm-5.2"))
    )
    check("正常结束不误标截断", data.get("_truncated") is False, str(data.get("_truncated")))
    check("正常结束的原因是空", not data.get("_trunc_reason"), str(data.get("_trunc_reason")))

    # ---------------- 四、思考内容必须留下来 ----------------
    print("\n[4] 思考内容：流式下不许丢")
    lines = sse(
        [{"choices": [{"delta": {"reasoning_content": "第一段思考"}}]},
         {"choices": [{"delta": {"reasoning_content": "第二段思考"}}]},
         {"choices": [{"delta": {"content": "答案在这里，够长了。"}}]}],
        finish="stop",
        usage={"completion_tokens": 30, "total_tokens": 60},
    )
    data, _ = asyncio.run(
        client._stream_once(_FakeClient(lines), "http://x", payload, None, time.perf_counter(), profile_for("glm-5.2"))
    )
    merged = str(data.get("_reasoning") or "")
    check("两段思考都拼上了",
          "第一段思考" in merged and "第二段思考" in merged, merged[:80])
    check("思考没混进正文",
          "思考" not in str(data["choices"][0]["message"].get("content") or ""),
          str(data["choices"][0]["message"].get("content"))[:60])

    # Claude 的 thinking 字段也要能取到
    lines = sse(
        [{"choices": [{"delta": {"thinking": "我在权衡"}}]},
         {"choices": [{"delta": {"content": "结论是 A，理由是成本最低。"}}]}],
        finish="stop",
    )
    data, _ = asyncio.run(
        client._stream_once(_FakeClient(lines), "http://x", payload, None, time.perf_counter(),
                            profile_for("claude-sonnet-4"))
    )
    check("Claude 的 thinking 也能取到",
          "我在权衡" in str(data.get("_reasoning") or ""), str(data.get("_reasoning"))[:60])

    # ---------------- 五、少量思考不许误判 ----------------
    print("\n[5] 不误判：正常模型带一点思考不该被当成推理模型")
    client2 = AIClient()
    lines = sse(
        [{"choices": [{"delta": {"content": "这是一段正常的完整回答，长度足够，不该被标成截断。"}}]}],
        finish="stop",
        usage={"completion_tokens": 40, "total_tokens": 70,
               "completion_tokens_details": {"reasoning_tokens": 2}},
    )
    data, _ = asyncio.run(
        client2._stream_once(_FakeClient(lines), "http://x", payload, None, time.perf_counter(),
                             profile_for("deepseek-chat"))
    )
    check("少量思考不误标截断", data.get("_truncated") is False)

    print("\n" + "=" * 68)
    total = PASS + FAIL
    print(f"结果：通过 {PASS} / {total}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
    print("=" * 68)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
