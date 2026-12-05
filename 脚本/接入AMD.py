# -*- coding: utf-8 -*-
"""AMD 免费 API 接入：一条命令完成探测、选模型、写配置。

为什么要这个脚本
----------------
AMD 的免费推理额度不是一个「官网明文密钥」，而是要登录自己账号去拿：

  ▸ **Token Factory（中国站）** https://developer.amd.com.cn/radeon/tokenfactory
    免费、常开、不需要额度；Key 以 ``rc-`` 开头；
    地址 ``https://developer.amd.com.cn/radeon/api/v1``
    同时支持 OpenAI 与 Anthropic 两种协议。

  ▸ **Token Lab（全球站）** https://notebooks.amd.com/tokenlab
    需要加入 AMD AI Developer Program；给 10 点额度、30 天有效期、
    每分钟 20 次；地址 ``https://api.tokenlab.amd.com/v1``

两站账号、密钥、额度互不相通（官方明确写了 API key 不能跨站用）。
所以「拿到 key 之后到底连哪一站、用哪个模型」必须**探测出来**，
不能靠猜 —— 猜错的表现是 401，而 401 分不清「key 错了」还是「站选错了」。

这个脚本做的事
--------------
  1. 按 key 前缀和探测结果判定属于哪一站
  2. 拉真实模型清单（不写死，平台会换模型）
  3. 逐个模型发一个最小请求，量首字延迟、看是不是推理模型
  4. 按「可用 → 延迟低 → 非推理优先」排序，推荐一个
  5. ``--apply`` 时写进 配置/配置.yaml，并回显掩码确认

跑法
----
  # 只测，不改配置（默认）
  .venv/Scripts/python.exe 脚本/接入AMD.py --key rc-xxxx

  # 测完写进配置
  .venv/Scripts/python.exe 脚本/接入AMD.py --key rc-xxxx --apply

  # key 也可以走环境变量，避免留在命令历史里
  $env:AMD_API_KEY="rc-xxxx"
  .venv/Scripts/python.exe 脚本/接入AMD.py --apply
"""
from __future__ import annotations

import argparse
import asyncio
import io
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

import httpx  # noqa: E402

CONFIG = _ROOT / "配置" / "配置.yaml"


@dataclass
class Site:
    key: str
    name: str
    base_url: str
    console: str
    note: str


SITES = [
    Site(
        key="china",
        name="AMD Token Factory（中国站）",
        base_url="https://developer.amd.com.cn/radeon/api/v1",
        console="https://developer.amd.com.cn/radeon/tokenfactory",
        note="免费常开，不需额度；key 以 rc- 开头；同一 key 支持 OpenAI 与 Anthropic 协议",
    ),
    Site(
        key="tokenlab",
        name="AMD Token Lab（全球站）",
        base_url="https://api.tokenlab.amd.com/v1",
        console="https://notebooks.amd.com/tokenlab",
        note="需加入 AMD AI Developer Program；10 点额度 / 30 天 / 20 RPM",
    ),
]


def mask(key: str) -> str:
    key = (key or "").strip()
    if len(key) <= 12:
        return "(过短)"
    return f"{key[:6]}…{key[-4:]}（{len(key)} 位）"


def head(text: str) -> None:
    print(f"\n{'─' * 62}")
    print(f"  {text}")
    print("─" * 62)


async def probe_site(site: Site, key: str) -> tuple[bool, list[str], str]:
    """返回 (是否可用, 模型列表, 说明)。"""
    hdr = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
            r = await c.get(site.base_url + "/models", headers=hdr)
            if r.status_code == 200:
                data = r.json()
                items = data.get("data") if isinstance(data, dict) else None
                models: list[str] = []
                for it in (items or []):
                    if isinstance(it, dict):
                        mid = it.get("id") or it.get("name")
                        if mid:
                            models.append(str(mid))
                    elif isinstance(it, str):
                        models.append(it)
                return True, models, f"HTTP 200，{len(models)} 个模型"
            body = r.text[:160].replace("\n", " ")
            return False, [], f"HTTP {r.status_code}：{body}"
    except Exception as exc:  # noqa: BLE001
        return False, [], f"{type(exc).__name__}: {str(exc)[:120]}"


async def try_model(site: Site, key: str, model: str, timeout: float = 60.0) -> dict:
    """发一个最小请求，量延迟并判断是不是推理模型。"""
    hdr = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "只回两个字：通了"}],
        "max_tokens": 64,
        "temperature": 0.1,
        "stream": False,
    }
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(site.base_url + "/chat/completions", headers=hdr, json=payload)
        cost = time.perf_counter() - t0
        if r.status_code != 200:
            return {"model": model, "ok": False, "cost": cost,
                    "why": f"HTTP {r.status_code}：{r.text[:120]}"}
        data = r.json()
        msg = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
        text = str(msg.get("content") or "")
        usage = data.get("usage") or {}
        detail = usage.get("completion_tokens_details") or {}
        reason_tokens = int(detail.get("reasoning_tokens") or 0)
        total_out = int(usage.get("completion_tokens") or 0)
        reasoning_heavy = bool(reason_tokens >= 50 and total_out
                               and reason_tokens / total_out >= 0.5)
        # 有些平台把思考放在独立字段
        for field in ("reasoning_content", "reasoning", "thinking"):
            if msg.get(field):
                reasoning_heavy = True
                break
        return {
            "model": model, "ok": bool(text.strip()), "cost": cost,
            "text": text.strip()[:40], "usage": usage,
            "reasoning_heavy": reasoning_heavy, "why": "" if text.strip() else "正文为空",
        }
    except Exception as exc:  # noqa: BLE001
        return {"model": model, "ok": False, "cost": time.perf_counter() - t0,
                "why": f"{type(exc).__name__}: {str(exc)[:110]}"}


def write_config(base_url: str, model: str, key: str) -> tuple[bool, str]:
    """把 ai 段改成 custom + 指定地址与模型。只动 ai 段的四个字段。"""
    import re

    if not CONFIG.exists():
        return False, f"找不到配置文件：{CONFIG}"
    text = CONFIG.read_text(encoding="utf-8")
    if not re.search(r"^ai:\s*$", text, re.MULTILINE):
        return False, "配置里没有 ai: 段，拒绝盲写"

    backup = CONFIG.with_suffix(".yaml.bak-amd")
    backup.write_text(text, encoding="utf-8")

    def set_field(src: str, field: str, value: str) -> str:
        pattern = re.compile(rf"^(\s{{2}}{field}:\s*).*$", re.MULTILINE)
        if pattern.search(src):
            return pattern.sub(lambda m: m.group(1) + value, src, count=1)
        # 字段不存在就插在 ai: 段的第一行后面
        return re.sub(r"(^ai:\s*$)", r"\1\n  " + field + ": " + value, src,
                      count=1, flags=re.MULTILINE)

    text = set_field(text, "provider", "custom")
    text = set_field(text, "base_url", base_url)
    text = set_field(text, "model", model)
    text = set_field(text, "api_key", key)
    try:
        CONFIG.write_text(text, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return False, f"写配置失败：{exc}"
    return True, str(backup)


async def main() -> int:
    ap = argparse.ArgumentParser(description="接入 AMD 免费模型 API")
    ap.add_argument("--key", default=os.environ.get("AMD_API_KEY", ""),
                    help="API Key（也可用环境变量 AMD_API_KEY）")
    ap.add_argument("--site", default="auto", choices=["auto", "china", "tokenlab"],
                    help="指定站点；auto = 两站都试")
    ap.add_argument("--model", default="", help="直接用这个模型，跳过自动挑选")
    ap.add_argument("--apply", action="store_true", help="测通后写进 配置/配置.yaml")
    ap.add_argument("--max-probe", type=int, default=6,
                    help="最多实测几个模型（每次都要真发请求，别贪多）")
    args = ap.parse_args()

    head("AMD 免费 API 接入")
    key = (args.key or "").strip()
    if not key:
        print("  没有拿到 Key。请先到下面任一站点登录并复制：")
        for s in SITES:
            print(f"\n  ▸ {s.name}")
            print(f"    控制台：{s.console}")
            print(f"    地址：  {s.base_url}")
            print(f"    说明：  {s.note}")
        print("\n  拿到后：")
        print("    .venv\\Scripts\\python.exe 脚本\\接入AMD.py --key <你的Key>")
        return 2
    print(f"  Key：{mask(key)}")

    # ---- 判定站点
    candidates = [s for s in SITES if args.site in ("auto", s.key)]
    if key.startswith("rc-"):
        candidates.sort(key=lambda s: 0 if s.key == "china" else 1)
        print("  前缀 rc- ：优先试中国站 Token Factory")

    chosen: Site | None = None
    models: list[str] = []
    for site in candidates:
        head(f"探测 {site.name}")
        ok, got, why = await probe_site(site, key)
        print(f"  {site.base_url}")
        print(f"  → {why}")
        if ok:
            chosen = site
            models = got
            break

    if chosen is None:
        print("\n  两站都没通过鉴权。请核对：")
        print("    1. Key 是否完整复制（中国站以 rc- 开头）")
        print("    2. 是不是拿了 A 站的 Key 去连 B 站（官方明确不通用）")
        print("    3. Key 是否已被吊销或点数耗尽")
        return 1

    print(f"\n  站点确定：{chosen.name}")
    if not models:
        print("  /models 没返回清单，改用常见模型名探测")
        models = ["DeepSeek-V4.1-Flash", "DeepSeek-V4-Flash", "Qwen3.8-27B", "Gemma-4-31B-IT"]
    else:
        print(f"  可用模型 {len(models)} 个：")
        for m in models[:12]:
            print(f"    - {m}")
        if len(models) > 12:
            print(f"    …… 另有 {len(models) - 12} 个")

    # ---- 实测
    head("逐个实测（真发请求）")
    probe_list = [args.model] if args.model else models[: max(1, args.max_probe)]
    results: list[dict] = []
    for m in probe_list:
        r = await try_model(chosen, key, m)
        results.append(r)
        if r["ok"]:
            flag = "推理优先" if r.get("reasoning_heavy") else "普通"
            print(f"  [可用] {m:<28} {r['cost']:5.2f}s  {flag}  回：{r.get('text','')[:20]}")
        else:
            print(f"  [不通] {m:<28} {r['cost']:5.2f}s  {r['why'][:80]}")

    usable = [r for r in results if r["ok"]]
    if not usable:
        print("\n  没有模型能正常返回内容。别写配置 —— 写进去只会让系统看起来坏了。")
        return 1

    # 排序：非推理优先 > 快
    usable.sort(key=lambda r: (bool(r.get("reasoning_heavy")), r["cost"]))
    best = usable[0]
    print(f"\n  推荐：{best['model']}（{best['cost']:.2f}s，"
          f"{'推理优先' if best.get('reasoning_heavy') else '普通'}）")

    if not args.apply:
        print("\n  （未写配置。确认无误后加 --apply 写入）")
        print(f"  将要写入：provider=custom　base_url={chosen.base_url}　model={best['model']}")
        return 0

    head("写入配置")
    ok, info = write_config(chosen.base_url, best["model"], key)
    if not ok:
        print(f"  失败：{info}")
        return 1
    print(f"  已写入 {CONFIG}")
    print(f"  旧配置备份：{info}")
    print(f"  provider : custom")
    print(f"  base_url : {chosen.base_url}")
    print(f"  model    : {best['model']}")
    print(f"  api_key  : {mask(key)}")

    # ---- 用项目自己的客户端再验一次（不走裸 httpx）
    head("用项目客户端复验")
    try:
        from wda.ai import reset_ai, get_ai

        reset_ai()
        ai = get_ai()
        t0 = time.perf_counter()
        res = await ai.chat(
            [{"role": "system", "content": "回答简短。"},
             {"role": "user", "content": "用一句话说明 3 乘 7 等于多少。"}],
            temperature=0.2, max_tokens=300, allow_offline=False,
        )
        print(f"  耗时 {time.perf_counter() - t0:.2f}s　模型回报 {res.model}")
        print(f"  正文：{(res.text or '')[:60]!r}")
        print(f"  思考长度 {len(res.reasoning or '')}　截断 {res.truncated}")
        if res.warnings:
            print(f"  警告：{res.warnings}")
    except Exception as exc:  # noqa: BLE001
        print(f"  客户端复验失败：{type(exc).__name__}: {str(exc)[:200]}")
        print("  （配置已写入，但这条路径没跑通 —— 先别拿它上台）")
        return 1

    print("\n  接入完成。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
