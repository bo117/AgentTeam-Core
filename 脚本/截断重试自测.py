"""截断重试的确定性自测（不调模型、不联网）。

对应 2026-11-30 实测故障：ai.max_tokens=2048，推理模型思考吃掉预算，
正文 0 字但请求「成功」，主管这一轮没有终态。这里验证重试策略：
正文不足就抬预算重试一次；抬不动或失败就保留原结果并带截断标记。

跑法：.venv/Scripts/python.exe 脚本/截断重试自测.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.ai.client import AIClient, ChatResult  # noqa: E402

FAILS: list[str] = []
CHECKS = 0


def check(name: str, got, want) -> None:
    global CHECKS
    CHECKS += 1
    if got != want:
        FAILS.append(f"{name}：期望 {want!r}，实际 {got!r}")


def make(ceiling: int = 32768, cfg_tokens: int = 2048):
    stub = SimpleNamespace(
        cfg=SimpleNamespace(max_tokens=cfg_tokens),
        preset=SimpleNamespace(max_output_tokens=ceiling),
        _reasoning_models_suspected={},
        endpoint=SimpleNamespace(model="m"),
        calls=[],
        queue=[],
    )

    async def fake_call(messages, **kw):
        stub.calls.append(kw)
        return stub.queue.pop(0)

    stub._call = fake_call
    return stub


def result(text: str, *, truncated: bool = False, tool_calls=None) -> ChatResult:
    return ChatResult(text=text, model="m", provider="p", latency=0.1,
                      truncated=truncated, tool_calls=list(tool_calls or []))


async def run() -> None:
    # 1) 空白 + 截断 → 抬到 16384 重试，拿回正文
    stub = make()
    stub.queue = [result("这是完整的答复正文。" * 3)]
    out = await AIClient._retry_if_emptied(
        stub, result("", truncated=True), [{"role": "user", "content": "x"}],
        model="m", max_tokens=None, json_mode=False)
    check("重试了一次", len(stub.calls), 1)
    check("重试预算", stub.calls[0].get("max_tokens"), 16384)
    check("返回更长的结果", out.text.startswith("这是完整"), True)
    check("重试结果不再标截断", out.truncated, False)
    check("模型被标记为推理优先", stub._reasoning_models_suspected.get("m"), True)

    # 2) 正文够长 → 不动
    stub = make()
    stub.queue = [result("y")]
    out = await AIClient._retry_if_emptied(
        stub, result("这是一段足够长的正常回复，确实不需要再重试一遍。" * 3, truncated=True),
        [{"role": "user", "content": "x"}], model="m", max_tokens=None)
    check("正文够长不重试", len(stub.calls), 0)
    check("原样返回", out.text.startswith("这是一段"), True)

    # 3) 工具调用不算空回复
    stub = make()
    stub.queue = [result("z")]
    out = await AIClient._retry_if_emptied(
        stub, result("", truncated=True, tool_calls=[{"name": "read_text_file"}]),
        [{"role": "user", "content": "x"}], model="m", max_tokens=None)
    check("有工具调用不重试", len(stub.calls), 0)

    # 4) 端点上限低于阈值 → 不重试（抬不动就别浪费一次调用）
    stub = make(ceiling=2048, cfg_tokens=2048)
    stub.queue = [result("w")]
    out = await AIClient._retry_if_emptied(
        stub, result("", truncated=True), [{"role": "user", "content": "x"}],
        model="m", max_tokens=None)
    check("抬不动就不重试", len(stub.calls), 0)

    # 5) 重试抛错 → 保留原结果（不把一次重试失败变成整轮失败）
    stub = make()
    stub.queue = []

    async def boom(messages, **kw):
        stub.calls.append(kw)
        raise RuntimeError("端点 400")

    stub._call = boom
    out = await AIClient._retry_if_emptied(
        stub, result("半", truncated=True), [{"role": "user", "content": "x"}],
        model="m", max_tokens=None)
    check("重试失败仍返回原结果", out.text, "半")
    check("原结果保留截断标记", out.truncated, True)

    # 6) 探测调用（16 token）被截断 → 不重试（否则健康检查会变成一次大调用）
    stub = make()
    stub.queue = [result("")]
    out = await AIClient._retry_if_emptied(
        stub, result("", truncated=True), [{"role": "user", "content": "x"}],
        model="m", max_tokens=16)
    check("探测调用不重试", len(stub.calls), 0)

    # 7) 重试结果也没变长 → 用原结果
    stub = make()
    stub.queue = [result("", truncated=True)]
    out = await AIClient._retry_if_emptied(
        stub, result("", truncated=True), [{"role": "user", "content": "x"}],
        model="m", max_tokens=None)
    check("没变长就用原结果", out.text, "")


def main() -> int:
    asyncio.run(run())
    print(f"共 {CHECKS} 项检查，失败 {len(FAILS)} 项")
    for line in FAILS:
        print("× " + line)
    print("== 结论：" + ("通过" if not FAILS else "不通过") + " ==")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
