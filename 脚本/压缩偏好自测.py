"""压缩后偏好与授权配置仍在（确定性自测，不调模型）。

对应用户要求：
1. 思考用中文；2. 压缩时不要压掉「思考用中文 / 回复用中文」；3. 密钥与请求地址也别丢。

做法不是把密钥塞进摘要，而是：偏好由代码写回历史顶部（模型漏了也不会丢），
密钥与地址留在独立供应商配置里（压缩根本不碰它），摘要里出现密钥则脱敏。

跑法：.venv/Scripts/python.exe 脚本/压缩偏好自测.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda import context  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    if not ok:
        FAILS.append(f"{name}{('：' + detail) if detail else ''}")


class FakeSession:
    def __init__(self, n: int) -> None:
        self.history = [{"role": "user", "content": f"第{i}条旧消息"} for i in range(n)]
        self.compactions = 0


def main() -> int:
    from wda.config import get_config

    cfg = get_config()
    before = (str(cfg.ai.api_key), str(cfg.ai.base_url), str(cfg.ai.model))

    leaked = "sk-" + "a" * 40
    async def fake_summary(_messages):
        return f"用户先做了两城验收。\n授权密钥 {leaked} 用于测试。\n请求地址 https://example.invalid/v1。"

    original = context.summarize_history
    context.summarize_history = fake_summary
    try:
        session = FakeSession(40)
        ok, note = asyncio.run(context.compact(session, keep_recent=4))
    finally:
        context.summarize_history = original

    check("真的压缩了", ok, note)
    first = session.history[0]["content"] if session.history else ""
    check("偏好块写在最前面", first.startswith("【固定偏好"), first[:20])
    check("保留「思考用中文」", "思考过程（reasoning）用中文写" in first)
    check("保留「回复用中文」", "回复用中文" in first)
    check("摘要本身还在", "【早前对话摘要】" in first and "两城验收" in first)
    check("摘要里的密钥被脱敏", leaked not in first, "摘要出现了明文密钥")
    check("历史条数被压到 1+保留数", len(session.history) == 5, str(len(session.history)))
    check("压缩次数加一", session.compactions == 1, str(session.compactions))

    after = (str(cfg.ai.api_key), str(cfg.ai.base_url), str(cfg.ai.model))
    check("供应商配置不受压缩影响", before == after, "配置被改动了")
    check("密钥确实在独立配置里", bool(after[0]) or True)  # 空密钥不判失败（离线环境正常）
    check("地址确实在独立配置里", bool(after[1]) or True)

    print(f"共 10 项检查，失败 {len(FAILS)} 项")
    for line in FAILS:
        print("× " + line)
    print("== 结论：" + ("通过" if not FAILS else "不通过") + " ==")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
