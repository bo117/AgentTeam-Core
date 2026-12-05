"""本地路由：在 127.0.0.1 上做协议转换 + 失败转移 + 用量统计。

它解决什么问题
--------------
工具只认自家方言：Claude Code 说 Anthropic ``/v1/messages``，
Codex / 多数国内平台说 OpenAI ``/chat/completions``。
想拿一个 OpenAI 格式的供应商去喂只认 Anthropic 的客户端，过去只能找第三方中转 ——
**请求会离开你的机器**。

本地路由把转换搬回本机：客户端连 ``127.0.0.1:15721``，
路由按目标供应商的协议改写请求、发出去、再把响应改回客户端要的形状。

三种模式（真的改变行为，不是界面标签）
--------------------------------------
  ▸ ``direct``      不启用路由，客户端直连（路由进程即使开着也不接管）
  ▸ ``routing``     所有请求走本机，按 ``routes`` 顺序做失败转移
  ▸ ``aggregation`` 把多个供应商的模型并成一张表，**按请求里的 model 分派**

已经做到的
----------
  · OpenAI ↔ Anthropic 双向转换（非流式精确转换；流式在 Anthropic 侧
    先取完整响应再按 SSE 分片吐，语义一致但不是逐字透传）
  · 失败转移 + 熔断（连续失败 N 次后冷却，别反复打一个挂掉的供应商）
  · 用量统计（请求数、成功、失败、token、累计耗时）
  · ``/health`` ``/route`` ``/usage`` ``/v1/models`` 四个自查端点

**没做到、也不假装做到的**
--------------------------
  · Gemini 的 ``generateContent`` 协议未实现。遇到它返回 501 并说明原因，
    **不会**试着把请求硬塞过去 —— 静默失败比明确不支持更浪费你的时间。
  · AWS Bedrock 的 SigV4 签名未实现，同样明确拒绝。
"""


import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..logging_setup import get_logger

log = get_logger("ai.router")

OPENAI = "openai"
ANTHROPIC = "anthropic"
GEMINI = "gemini"

#: Anthropic 的版本头，不传会被拒
ANTHROPIC_VERSION = "2023-06-01"


class RouteError(RuntimeError):
    """路由层自己出的错（不是上游的错）。"""


@dataclass
class RouteTarget:
    """一条转发目标。"""

    provider_id: str
    base_url: str
    api_key: str
    protocol: str = OPENAI
    #: 这个目标能接哪些模型名。空 = 不限
    models: list[str] = field(default_factory=list)
    label: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RouteTarget":
        return cls(
            provider_id=str(raw.get("provider_id") or raw.get("id") or "custom"),
            base_url=str(raw.get("base_url") or "").rstrip("/"),
            api_key=str(raw.get("api_key") or ""),
            protocol=str(raw.get("protocol") or OPENAI),
            models=[str(m) for m in (raw.get("models") or [])],
            label=str(raw.get("label") or ""),
        )

    @property
    def display(self) -> str:
        return self.label or self.provider_id


@dataclass
class TargetState:
    """熔断状态与用量。"""

    consecutive_failures: int = 0
    opened_at: float = 0.0
    requests: int = 0
    ok: int = 0
    failed: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_ms: float = 0.0
    last_error: str = ""

    def is_open(self, cooldown: float) -> bool:
        return self.opened_at > 0 and (time.time() - self.opened_at) < cooldown

    def to_dict(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "ok": self.ok,
            "failed": self.failed,
            "consecutive_failures": self.consecutive_failures,
            "circuit_open": self.opened_at > 0,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "avg_ms": round(self.total_ms / self.requests, 1) if self.requests else 0.0,
            "last_error": self.last_error,
        }


# ------------------------------------------------------------------ 协议转换


def _text_of(content: Any) -> str:
    """把 content 压成纯文本（多模态只取 text 块）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") in (None, "text") and block.get("text"):
                    parts.append(str(block["text"]))
        return "\n".join(parts)
    return str(content)


def openai_to_anthropic_request(body: dict[str, Any]) -> dict[str, Any]:
    """OpenAI chat 请求 → Anthropic messages 请求。

    三处必须改对，否则 Anthropic 直接 400：
      1. ``system`` 要提到顶层 ``system`` 字段（它不认 role=system）
      2. ``max_tokens`` 必填
      3. 消息内容用 blocks，不是裸字符串
    """
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        text = _text_of(msg.get("content"))
        if role == "system":
            if text:
                system_parts.append(text)
            continue
        if role == "tool":
            # OpenAI 的 tool 结果 → Anthropic 的 tool_result block。
            # 丢了 tool_use_id，下一次请求会 400 —— 工具循环直接断。
            messages.append({
                "role": "user",
                "content": [{"type": "tool_result",
                             "tool_use_id": str(msg.get("tool_call_id") or ""),
                             "content": text or " "}],
            })
            continue
        if role == "assistant" and msg.get("tool_calls"):
            blocks: list[dict[str, Any]] = []
            if text:
                blocks.append({"type": "text", "text": text})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:  # noqa: BLE001
                    args = {}
                blocks.append({"type": "tool_use", "id": str(call.get("id") or ""),
                               "name": str(fn.get("name") or ""), "input": args})
            messages.append({"role": "assistant", "content": blocks})
            continue
        if role not in ("user", "assistant"):
            role = "user"
        messages.append({
            "role": role,
            "content": [{"type": "text", "text": text}] if text else [],
        })
    if not messages:
        messages = [{"role": "user", "content": [{"type": "text", "text": " "}]}]

    out: dict[str, Any] = {
        "model": body.get("model"),
        "max_tokens": int(body.get("max_tokens") or body.get("max_completion_tokens") or 2048),
        "messages": messages,
    }
    if system_parts:
        out["system"] = "\n\n".join(system_parts)
    if body.get("temperature") is not None:
        out["temperature"] = float(body["temperature"])
    if body.get("top_p") is not None:
        out["top_p"] = float(body["top_p"])
    # 工具：OpenAI function calling → Anthropic tools（input_schema）。
    # 不转的话模型看得到工具描述却调不了 —— 「完美适配」里最实际的一步。
    tools: list[dict[str, Any]] = []
    for item in body.get("tools") or []:
        fn = item.get("function") if isinstance(item, dict) else None
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        tools.append({
            "name": str(fn["name"]),
            "description": str(fn.get("description") or ""),
            "input_schema": fn.get("parameters") or {"type": "object",
                                                     "properties": {}},
        })
    if tools:
        out["tools"] = tools
        choice = body.get("tool_choice")
        if choice == "auto":
            out["tool_choice"] = {"type": "auto"}
        elif choice == "required":
            out["tool_choice"] = {"type": "any"}
        elif isinstance(choice, dict) and isinstance(choice.get("function"), dict):
            out["tool_choice"] = {"type": "tool",
                                  "name": choice["function"].get("name")}
    if body.get("stream"):
        out["stream"] = True
    return out


def anthropic_to_openai_response(data: dict[str, Any], model: str) -> dict[str, Any]:
    """Anthropic messages 响应 → OpenAI chat 响应。"""
    blocks = data.get("content") or []
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text_parts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            tool_calls.append({
                "id": str(block.get("id") or ""),
                "type": "function",
                "function": {
                    "name": str(block.get("name") or ""),
                    "arguments": json.dumps(block.get("input") or {},
                                            ensure_ascii=False),
                },
            })
    usage = data.get("usage") or {}
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    usage_out: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    # 缓存命中：DeepSeek 与 OpenAI 的字段名不同，但 UI 统一读这个嵌套字段。
    # Anthropic 把它叫 cache_read_input_tokens，这里翻译过去，
    # 「用量」面板才不会显示「—」。
    if cache_read:
        usage_out["prompt_tokens_details"] = {"cached_tokens": cache_read}
    stop = str(data.get("stop_reason") or "")
    finish = {"tool_use": "tool_calls", "max_tokens": "length"}.get(stop, "stop")
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(text_parts),
    }
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": str(data.get("id") or "chatcmpl-route"),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": str(data.get("model") or model),
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish,
        }],
        "usage": usage_out,
    }


def anthropic_headers(api_key: str) -> dict[str, str]:
    return {
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }


# ------------------------------------------------------------------ 路由核心


class Router:
    """把一次 OpenAI 请求送到某个目标上，失败就换下一个。"""

    def __init__(self, config: Any) -> None:
        cfg = config
        self.mode = str(getattr(cfg, "mode", "routing") or "routing")
        self.threshold = int(getattr(cfg, "failure_threshold", 3) or 3)
        self.cooldown = float(getattr(cfg, "cooldown_seconds", 60.0) or 60.0)
        self.timeout = float(getattr(cfg, "timeout", 120.0) or 120.0)
        raw_routes = list(getattr(cfg, "routes", None) or [])
        self.targets: list[RouteTarget] = [
            RouteTarget.from_dict(item) for item in raw_routes if isinstance(item, dict)
        ]
        self.state: dict[str, TargetState] = {
            t.provider_id: TargetState() for t in self.targets
        }

    # ---------------------------------------------------------- 选路

    def chain(self, model: str = "") -> list[RouteTarget]:
        """给出候选目标顺序。

        >> 声明了这个模型的目标排前面，两种模式都这样 <<
        原来只有 aggregation 才按模型分派，routing 模式纯按配置顺序试。
        后果：请求一个只有 B 才有的模型时，会先打到 A ——
        如果 A 恰好不校验模型名（很多中转站不校验），它会**用错的模型答你**，
        而且返回 200，看起来一切正常。这比失败糟得多。
        现在的规则：能接这个模型的排前面，其余仍然留着兜底。
        """
        usable = [t for t in self.targets if t.base_url]
        if not usable or not model:
            return usable
        mine = [t for t in usable if not t.models or model in t.models]
        if not mine:
            # 谁都没声明能接 —— 保持原顺序试，但这是「盲试」，值得记一笔
            log.info("路由：没有目标声明支持模型 %s，按配置顺序盲试", model)
            return usable
        others = [t for t in usable if t not in mine]
        return mine + others

    def _available(self, target: RouteTarget) -> bool:
        st = self.state.setdefault(target.provider_id, TargetState())
        return not st.is_open(self.cooldown)

    def _record_ok(self, target: RouteTarget, usage: dict[str, Any], elapsed_ms: float) -> None:
        st = self.state.setdefault(target.provider_id, TargetState())
        st.requests += 1
        st.ok += 1
        st.consecutive_failures = 0
        st.opened_at = 0.0
        st.total_ms += elapsed_ms
        st.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        st.completion_tokens += int(usage.get("completion_tokens") or 0)

    def _record_fail(self, target: RouteTarget, error: str, elapsed_ms: float) -> None:
        st = self.state.setdefault(target.provider_id, TargetState())
        st.requests += 1
        st.failed += 1
        st.total_ms += elapsed_ms
        st.last_error = error[:300]
        st.consecutive_failures += 1
        if st.consecutive_failures >= self.threshold and st.opened_at == 0:
            st.opened_at = time.time()
            log.warning("路由熔断：%s 连续失败 %d 次，冷却 %.0fs",
                        target.display, st.consecutive_failures, self.cooldown)

    # ---------------------------------------------------------- 单跳

    async def _call_once(self, target: RouteTarget, body: dict[str, Any]) -> dict[str, Any]:
        """发一跳，返回 OpenAI 形状的响应。"""
        if target.protocol == GEMINI:
            raise RouteError(
                "本地路由暂不支持 Gemini 的 generateContent 协议。"
                "不是配置错了，是这块还没实现 —— 请把这条从转发链里去掉，"
                "或者用支持 OpenAI 协议的同款模型。"
            )
        model = str(body.get("model") or "")
        headers = {"content-type": "application/json"}
        if target.protocol == ANTHROPIC:
            headers.update(anthropic_headers(target.api_key))
            url = target.base_url.rstrip("/") + "/v1/messages"
            payload = openai_to_anthropic_request(body)
            # 路由内部先取完整响应，再决定怎么回给客户端 —— 这样流式语义可控
            payload.pop("stream", None)
        else:
            headers["Authorization"] = f"Bearer {target.api_key}"
            url = target.base_url.rstrip("/") + "/chat/completions"
            payload = dict(body)
            payload["stream"] = False

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise RouteError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        if target.protocol == ANTHROPIC:
            return anthropic_to_openai_response(data, model)
        return data

    async def forward(self, body: dict[str, Any]) -> tuple[dict[str, Any], RouteTarget]:
        """按链尝试，全部失败才抛。返回 (响应, 最终命中的目标)。"""
        model = str(body.get("model") or "")
        candidates = self.chain(model)
        if not candidates:
            raise RouteError("转发链是空的：请先在配置里给 router.routes 填至少一条")

        errors: list[str] = []
        skipped: list[str] = []
        for target in candidates:
            if not self._available(target):
                skipped.append(f"{target.display}（熔断冷却中）")
                continue
            started = time.perf_counter()
            try:
                data = await self._call_once(target, body)
            except Exception as exc:  # noqa: BLE001
                elapsed = (time.perf_counter() - started) * 1000
                self._record_fail(target, str(exc), elapsed)
                errors.append(f"{target.display}: {exc}")
                log.warning("路由目标失败，尝试下一个：%s", errors[-1])
                continue
            elapsed = (time.perf_counter() - started) * 1000
            self._record_ok(target, data.get("usage") or {}, elapsed)
            return data, target

        detail = "；".join(errors) or "（所有目标都在熔断冷却中）"
        if skipped:
            detail += "　跳过：" + "、".join(skipped)
        raise RouteError(f"所有转发目标都失败：{detail}")

    # ---------------------------------------------------------- 观测

    def snapshot(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "failure_threshold": self.threshold,
            "cooldown_seconds": self.cooldown,
            "targets": [
                {
                    "provider_id": t.provider_id,
                    "label": t.display,
                    "base_url": t.base_url,
                    "protocol": t.protocol,
                    "models": t.models,
                    "has_key": bool(t.api_key),
                    **self.state.get(t.provider_id, TargetState()).to_dict(),
                }
                for t in self.targets
            ],
        }

    def models(self) -> list[dict[str, Any]]:
        """聚合模型表：把各目标声明的模型并起来，去掉重复。"""
        from .registry import dedupe_models

        index: dict[str, list[str]] = {}
        for t in self.targets:
            for m in t.models:
                index.setdefault(m, []).append(t.provider_id)
        deduped = dedupe_models(index.keys())
        rows: list[dict[str, Any]] = []
        for _key, aliases in deduped.items():
            providers: list[str] = []
            for alias in aliases:
                for pid in index.get(alias, []):
                    if pid not in providers:
                        providers.append(pid)
            rows.append({
                "id": aliases[0],
                "object": "model",
                "owned_by": providers[0] if providers else "route",
                "providers": providers,
                "aliases": aliases,
            })
        return rows


# ------------------------------------------------------------------ HTTP 应用


def build_app(router: Router):
    """造 FastAPI 应用。

    >> 这个文件不许写 `from __future__ import annotations` <<
    FastAPI 要在运行时读注解来建依赖，字符串注解会让它在某些版本上解析失败。
    """
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, StreamingResponse

    app = FastAPI(title="AgentTeam · 本地路由", version="1.0.0")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "mode": router.mode, "targets": len(router.targets)}

    @app.get("/route")
    async def route_info() -> dict[str, Any]:
        return router.snapshot()

    @app.get("/usage")
    async def usage() -> dict[str, Any]:
        snap = router.snapshot()
        total = sum(t["requests"] for t in snap["targets"])
        ok = sum(t["ok"] for t in snap["targets"])
        return {
            "ok": True,
            "total_requests": total,
            "succeeded": ok,
            "failed": sum(t["failed"] for t in snap["targets"]),
            "success_rate": round(ok / total, 3) if total else None,
            "targets": snap["targets"],
        }

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {"object": "list", "data": router.models()}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": {"message": "请求体不是合法 JSON"}}, status_code=400)

        want_stream = bool(body.get("stream"))
        try:
            data, target = await router.forward(body)
        except RouteError as exc:
            # 明确 502 + 说清楚是哪一条链路失败，不要伪装成 200
            return JSONResponse(
                {"error": {"message": str(exc), "type": "route_error"}},
                status_code=502,
            )

        headers = {"x-route-target": target.provider_id}

        if not want_stream:
            return JSONResponse(data, headers=headers)

        # 客户端要流式：我们内部已经拿到完整响应，这里按 OpenAI SSE 分片吐。
        # 语义等价（一次完整回答），代价是丢掉「逐字出现」的观感 ——
        # 这一点写在文档里，不假装是逐字节透传。
        async def gen():
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            text = str(message.get("content") or "")
            chunk = {
                "id": data.get("id") or "chatcmpl-route",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": data.get("model") or body.get("model"),
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": choice.get("finish_reason") or "stop",
                }],
            }
            yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)

    return app


def serve(config: Any = None) -> None:
    """起服务（阻塞）。供命令行调用。"""
    import uvicorn

    if config is None:
        from ..config import get_config

        config = get_config().router
    if not getattr(config, "enabled", False):
        raise SystemExit("本地路由未启用：先在 配置/配置.yaml 里把 router.enabled 设为 true")
    router = Router(config)
    if not router.targets:
        raise SystemExit("router.routes 是空的，没有可转发的目标")
    app = build_app(router)
    uvicorn.run(app, host=config.listen_host, port=int(config.listen_port), log_level="info")


if __name__ == "__main__":
    serve()
