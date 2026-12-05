# -*- coding: utf-8 -*-
"""本地路由自测：用假上游验证转发、协议转换、失败转移、熔断。

为什么不能只测函数
------------------
「路由」这类东西最容易被自己骗过：单测里把 `forward()` 调通，
就以为整条链能用。真正会坏的是 HTTP 那层 —— 路径拼错、鉴权头漏了、
流式形状不对、失败之后没换人。这些只有**真起服务、真发请求**才验得出来。

这里起三个真实 HTTP 服务：
  ▸ upstream-A  OpenAI 协议，可以被要求返回 500
  ▸ upstream-B  Anthropic 协议，会检查自己收到的是不是转好的格式
  ▸ router      被测对象，监听随机端口

然后像普通客户端那样去打它。

跑法：
  .venv/Scripts/python.exe 脚本/本地路由自测.py
"""
from __future__ import annotations

import asyncio
import io
import json
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from wda.ai.router import Router, build_app  # noqa: E402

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


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(app, port: int) -> threading.Thread:
    """在后台线程里起一个 uvicorn，返回线程。"""
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)

    def run() -> None:
        asyncio.run(server.serve())

    th = threading.Thread(target=run, daemon=True)
    th.start()
    # 等就绪：轮询端口，不 sleep 固定时间
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return th
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"服务没起来：{port}")


# ---------------------------------------------------------------- 假上游


def make_openai_upstream(calls: list[dict]) -> FastAPI:
    app = FastAPI()

    @app.post("/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        calls.append(body)
        if body.get("model") == "fail-me":
            return JSONResponse({"error": {"message": "上游炸了"}}, status_code=500)
        return {
            "id": "chatcmpl-A",
            "object": "chat.completion",
            "model": body.get("model"),
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "来自 upstream-A"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }

    return app


def make_anthropic_upstream(calls: list[dict]) -> FastAPI:
    app = FastAPI()

    @app.post("/v1/messages")
    async def messages(request: Request):
        body = await request.json()
        calls.append(body)
        # 记录它到底收到了什么形状，供断言
        block_ok = all(
            isinstance(m.get("content"), list) and
            all(isinstance(b, dict) and b.get("type") == "text" for b in m["content"])
            for m in body.get("messages") or []
        )
        has_key = bool(request.headers.get("x-api-key"))
        has_ver = bool(request.headers.get("anthropic-version"))
        return {
            "id": "msg_B",
            "type": "message",
            "role": "assistant",
            "model": body.get("model"),
            "content": [{"type": "text",
                         "text": f"来自 upstream-B（blocks={block_ok} key={has_key} ver={has_ver} "
                                 f"system={bool(body.get('system'))}）"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 9},
        }

    return app


def make_gemini_upstream() -> FastAPI:
    app = FastAPI()

    @app.post("/v1beta/models/{name}:generateContent")
    async def gen(name: str, request: Request):
        return {"candidates": [{"content": {"parts": [{"text": "不该走到这里"}]}}]}

    return app


# ---------------------------------------------------------------- 主流程


def main() -> int:
    print("=" * 68)
    print("本地路由自测（真起服务、真发请求）")
    print("=" * 68)

    openai_calls: list[dict] = []
    anthropic_calls: list[dict] = []

    port_a = free_port()
    port_b = free_port()
    port_g = free_port()
    port_r = free_port()
    serve(make_openai_upstream(openai_calls), port_a)
    serve(make_anthropic_upstream(anthropic_calls), port_b)
    serve(make_gemini_upstream(), port_g)
    print(f"  假上游：A=openai:{port_a}  B=anthropic:{port_b}  G=gemini:{port_g}")

    cfg = SimpleNamespace(
        mode="routing",
        routes=[
            {"provider_id": "alpha", "label": "A·OpenAI", "base_url": f"http://127.0.0.1:{port_a}",
             "api_key": "key-a", "protocol": "openai", "models": ["m1", "fail-me"]},
            {"provider_id": "beta", "label": "B·Anthropic", "base_url": f"http://127.0.0.1:{port_b}",
             "api_key": "key-b", "protocol": "anthropic", "models": ["m2"]},
            {"provider_id": "gama", "label": "G·Gemini", "base_url": f"http://127.0.0.1:{port_g}",
             "api_key": "key-g", "protocol": "gemini", "models": ["mg"]},
        ],
        failure_threshold=2,
        cooldown_seconds=300.0,
        timeout=20.0,
    )
    router = Router(cfg)
    serve(build_app(router), port_r)
    base = f"http://127.0.0.1:{port_r}"
    print(f"  路由：{base}")

    # >> 单独一个只含 Gemini 的路由 <<
    # 混在同一个链里测「不支持 Gemini」是测不出来的：
    # 请求会先打到 A（失败）、再由 B 接住 —— 换人成功，压根没轮到 G。
    # 那是正确行为，不是缺陷。要验拒绝，链里必须只有 G。
    port_rg = free_port()
    router_g = Router(SimpleNamespace(
        mode="routing",
        routes=[{"provider_id": "gama", "label": "G·Gemini",
                 "base_url": f"http://127.0.0.1:{port_g}",
                 "api_key": "key-g", "protocol": "gemini", "models": ["mg"]}],
        failure_threshold=2, cooldown_seconds=300.0, timeout=20.0,
    ))
    serve(build_app(router_g), port_rg)
    base_g = f"http://127.0.0.1:{port_rg}"
    print(f"  路由（仅 Gemini）：{base_g}")

    async def run_checks() -> None:
        async with httpx.AsyncClient(timeout=30) as c:
            # ---------------- 1 健康与选路 ----------------
            r = await c.get(base + "/health")
            check("健康检查可访问", r.status_code == 200 and r.json().get("ok") is True, r.text[:80])
            r = await c.get(base + "/route")
            snap = r.json()
            check("选路快照列出全部目标", len(snap.get("targets") or []) == 3,
                  str([t.get("provider_id") for t in snap.get("targets") or []]))

            # ---------------- 2 原样转发（openai → openai） ----------------
            r = await c.post(base + "/v1/chat/completions", json={
                "model": "m1",
                "messages": [{"role": "user", "content": "你好"}],
            })
            body = r.json()
            text = (body.get("choices") or [{}])[0].get("message", {}).get("content", "")
            check("OpenAI 目标原样转发", r.status_code == 200 and "upstream-A" in text,
                  f"{r.status_code} {text}")
            check("响应头标出命中的是 A", r.headers.get("x-route-target") == "alpha",
                  r.headers.get("x-route-target", ""))

            # ---------------- 3 协议转换（openai 客户端 → anthropic 上游） ----------------
            anthropic_calls.clear()
            r = await c.post(base + "/v1/chat/completions", json={
                "model": "m2",
                "messages": [
                    {"role": "system", "content": "你是AgentTeam，不要用 emoji"},
                    {"role": "user", "content": "查一下库存"},
                ],
            })
            body = r.json()
            text = (body.get("choices") or [{}])[0].get("message", {}).get("content", "")
            check("Anthropic 目标能回 OpenI 形状", r.status_code == 200 and "upstream-B" in text,
                  f"{r.status_code} {text[:80]}")
            check("上游收到的是 blocks 形状", "blocks=True" in text, text[:120])
            check("鉴权头带上了 x-api-key 与版本", "key=True" in text and "ver=True" in text, text[:120])
            check("system 被提到顶层（不是塞进 messages）",
                  "system=True" in text, text[:120])
            got = anthropic_calls[-1] if anthropic_calls else {}
            check("Anthropic 请求里没有 role=system 的消息",
                  all(m.get("role") != "system" for m in got.get("messages") or []),
                  str(got.get("messages"))[:120])
            check("Anthropic 请求带 max_tokens（它必填）",
                  int(got.get("max_tokens") or 0) > 0, str(got.get("max_tokens")))
            check("usage 被换算成 OpenAI 字段",
                  (body.get("usage") or {}).get("total_tokens") == 14,
                  str(body.get("usage")))

            # ---------------- 4 失败转移 ----------------
            r = await c.post(base + "/v1/chat/completions", json={
                "model": "fail-me",
                "messages": [{"role": "user", "content": "这条会打到 A 然后 500"}],
            })
            body = r.json()
            text = (body.get("choices") or [{}])[0].get("message", {}).get("content", "")
            check("主目标 500 后自动换到下一家", r.status_code == 200 and "upstream-B" in text,
                  f"{r.status_code} {text[:80]}")
            check("换人后响应头指向 B", r.headers.get("x-route-target") == "beta",
                  r.headers.get("x-route-target", ""))

            # ---------------- 5 用量统计 ----------------
            r = await c.get(base + "/usage")
            usage = r.json()
            rows = {t["provider_id"]: t for t in usage.get("targets") or []}
            check("A 记到了失败", rows.get("alpha", {}).get("failed", 0) >= 1,
                  str(rows.get("alpha")))
            check("B 记到了成功与 token",
                  rows.get("beta", {}).get("ok", 0) >= 1 and
                  rows.get("beta", {}).get("completion_tokens", 0) > 0,
                  str(rows.get("beta")))
            check("成功率算得出来", isinstance(usage.get("success_rate"), float),
                  str(usage.get("success_rate")))

            # ---------------- 6 熔断 ----------------
            # 阈值是 2，再打一次 fail-me 就该熔断
            await c.post(base + "/v1/chat/completions", json={
                "model": "fail-me", "messages": [{"role": "user", "content": "再炸一次"}],
            })
            r = await c.get(base + "/route")
            snap = r.json()
            alpha = next(t for t in snap["targets"] if t["provider_id"] == "alpha")
            check("连续失败达到阈值后熔断", alpha.get("circuit_open") is True,
                  str(alpha.get("consecutive_failures")))
            before = len(openai_calls)
            await c.post(base + "/v1/chat/completions", json={
                "model": "fail-me", "messages": [{"role": "user", "content": "熔断期间不应再打 A"}],
            })
            check("熔断期间不再打 A（跳过）", len(openai_calls) == before,
                  f"A 被调用次数 {len(openai_calls) - before}")

            # ---------------- 7 不支持的协议要明确拒绝 ----------------
            r = await c.post(base_g + "/v1/chat/completions", json={
                "model": "mg", "messages": [{"role": "user", "content": "走 gemini"}],
            })
            body = r.json()
            msg = json.dumps(body, ensure_ascii=False)
            check("Gemini 目标返回 502 而不是假装成功", r.status_code == 502,
                  f"{r.status_code}")
            check("拒绝理由点明 generateContent", "generateContent" in msg, msg[:140])
            check("拒绝时说清是没实现，不是配置错", "还没实现" in msg, msg[:160])

            # ---------------- 8 模型聚合去重 ----------------
            r = await c.get(base + "/v1/models")
            data = r.json().get("data") or []
            ids = [m["id"] for m in data]
            check("模型表能列出来", len(ids) >= 4, str(ids))
            check("模型表不重复", len(ids) == len(set(ids)), str(ids))
            check("模型带上所属供应商",
                  all(m.get("providers") for m in data), str(data[:1]))

            # ---------------- 9 流式形状 ----------------
            async with c.stream("POST", base + "/v1/chat/completions", json={
                "model": "m1", "stream": True,
                "messages": [{"role": "user", "content": "流式来一段"}],
            }) as resp:
                chunks = [line async for line in resp.aiter_lines() if line.startswith("data:")]
            check("流式返回 SSE data 行", len(chunks) >= 2, str(chunks[:2]))
            check("流式以 [DONE] 收尾", chunks[-1].strip() == "data: [DONE]",
                  chunks[-1] if chunks else "")
            first = json.loads(chunks[0][5:].strip())
            check("流式首块是 chunk 形状且带内容",
                  first.get("object") == "chat.completion.chunk" and
                  bool(first["choices"][0]["delta"].get("content")),
                  json.dumps(first, ensure_ascii=False)[:120])

    try:
        asyncio.run(run_checks())
    finally:
        pass

    print("\n" + "=" * 68)
    total = PASS + FAIL
    print(f"结果：通过 {PASS} / {total}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
    print("=" * 68)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
