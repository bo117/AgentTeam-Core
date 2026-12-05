#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""真实模型能力自测：对话、JSON、原生工具调用，绝不执行工具。

默认跑离线假响应回归；加 --live 才真联网。
真实 Key 只从 INTERNAI_API_KEY 环境变量读取，不写文件、不打印。
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.ai.client import AIClient, AIError, ChatResult, _text_tool_calls  # noqa: E402
from wda.ai.model_profile import profile_for  # noqa: E402
from wda.ai.providers import ResolvedEndpoint, get_preset  # noqa: E402
from wda.collab import redact  # noqa: E402
from wda.config import get_config  # noqa: E402


class FakeClient(AIClient):
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def fake_client(responses):
    client = FakeClient(responses)
    client.endpoint = SimpleNamespace(model="Sage-A1.5", provider_id="internai")
    return client


def unit_checks() -> list[str]:
    failures = []

    def check(name, ok, detail=""):
        print(("PASS " if ok else "FAIL ") + name)
        if not ok:
            failures.append(name)
            if detail:
                print("     " + str(detail))

    profile = profile_for("Sage-A1.5")
    check("书生预设使用准确模型 ID", get_preset("internai").default_model() == "Sage-A1.5")
    check("Sage 识别为原生工具与 JSON 模型", profile.tool_style == "native" and profile.json_style == "native")
    check("Sage 思考计入输出预算", profile.reasoning_heavy is True)
    check("Sage 最小输出预算为 12288", profile.min_output_tokens == 12_288)
    check("Sage 上下文为 256K", profile.context_window == 262_144)
    check("Sage 支持关闭思考", profile.supports_thinking_toggle is True)

    tools = [{"type": "function", "function": {"name": "domain.list", "parameters": {"type": "object"}}}]
    xml = ('<invoke name="domain_list"><parameter name="none">x'
           + chr(60) + '/parameter>' + chr(60) + '/invoke>')
    recovered = _text_tool_calls(xml, tools)
    check("XML 文本工具调用可恢复且工具名映射正确",
          len(recovered) == 1 and recovered[0]["name"] == "domain.list", str(recovered))
    check("XML 文本工具调用拒绝清单外工具",
          _text_tool_calls('<invoke name="evil">' + chr(60) + '/invoke>', tools) == [])
    function_xml = (chr(60) + 'tool_call>' + chr(60) + 'function=domain_list>'
                    + chr(60) + 'parameter=brief>x' + chr(60) + '/parameter>'
                    + chr(60) + '/function>' + chr(60) + '/tool_call>')
    recovered = _text_tool_calls(function_xml, tools)
    check("function= 文本工具调用格式可恢复",
          len(recovered) == 1 and recovered[0]["name"] == "domain.list", str(recovered))

    client = fake_client([
        ChatResult(text="可用", reasoning="先核验请求", usage={"total_tokens": 10}),
        ChatResult(text='{"probe":"sage","ok":true}'),
        ChatResult(text="", tool_calls=[{"name": "capture_probe", "args": {"value": 7}}]),
    ])
    report = asyncio.run(client.capability_check())
    check("三项能力全部通过", report["ok"] and all(report["checks"].values()))
    check("思考长度被验收", report["reasoning_chars"] == 5)
    check("工具探针不执行真实工具", len(client.calls) == 3 and "tools" in client.calls[-1])

    client = fake_client([
        ChatResult(text=""),
        ChatResult(text='{"probe":"sage","ok":true}'),
        ChatResult(text="", tool_calls=[]),
    ])
    report = asyncio.run(client.capability_check())
    check("空正文不会冒充成功", report["checks"]["chat"] is False and report["ok"] is False)

    client = fake_client([AIError("HTTP 401 invalid_api_key sk-unit-secret")])
    report = asyncio.run(client.capability_check())
    check("鉴权失败立即停止后续请求", len(client.calls) == 1 and report["checks"]["json"] is False)
    check("诊断输出不泄露 Key", "sk-unit-secret" not in json.dumps(report, ensure_ascii=False))
    return failures


async def live_check() -> dict:
    key = os.environ.get("INTERNAI_API_KEY", "").strip()
    if not key:
        raise SystemExit("真实自测需要 INTERNAI_API_KEY 环境变量；脚本不会读取聊天记录或配置文件中的 Key。")
    preset = get_preset("internai")
    endpoint = ResolvedEndpoint(
        provider_id="internai", provider_label=preset.label,
        base_url=os.environ.get("WDA_LIVE_BASE_URL", preset.base_url),
        model=os.environ.get("WDA_LIVE_MODEL", "Sage-A1.5"),
        api_key=key, temperature=0.2, top_p=0.95,
    )
    client = AIClient(endpoint)
    client.cfg = get_config().ai.model_copy(update={
        "fallback_models": [], "allow_offline_fallback": False,
        "max_retries": 0, "timeout": 20.0,
        "stream_idle_timeout": 25.0, "stream_total_timeout": 35.0,
    })
    try:
        async with asyncio.timeout(125):
            return await client.capability_check()
    finally:
        await client.aclose()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="真联网；Key 只从环境变量读取")
    args = parser.parse_args()
    failures = unit_checks()
    if args.live:
        report = asyncio.run(live_check())
        safe = redact(json.dumps(report, ensure_ascii=False, indent=2))
        print(safe)
        if not report.get("ok"):
            failures.append("真实模型能力")
    print(f"\n结果：{'失败 ' + str(len(failures)) if failures else '全部通过'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
