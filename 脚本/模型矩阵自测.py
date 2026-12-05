# -*- coding: utf-8 -*-
"""跨厂商模型能力矩阵自测。

压的是最容易被忽略、但换模型后必然踩到的那几处：
  ▸ system 角色不被支持时，人格和规矩**不许丢**
  ▸ 不认识的新模型**不许崩**，要走保守默认
  ▸ 思考字段四个名字都要认，且不许重复拼
  ▸ JSON 要法要按家族给，不能一套提示词通吃
  ▸ 窗口后缀（128k/32k）要盖过家族默认值

跑法：
  .venv/Scripts/python.exe 脚本/模型矩阵自测.py
"""
from __future__ import annotations

import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from wda.ai.model_profile import (  # noqa: E402
    JSONStyle,
    ToolStyle,
    describe_matrix,
    extract_reasoning,
    json_instruction,
    normalize_messages,
    normalize_tools,
    profile_for,
)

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


def main() -> int:
    print("=" * 68)
    print("跨厂商模型能力矩阵自测")
    print("=" * 68)

    # ---------------- 一、家族识别 ----------------
    print("\n[1] 家族识别：常见模型要认得出")
    cases = {
        "deepseek-chat": "deepseek",
        "deepseek-reasoner": "deepseek",
        "glm-5.2": "glm",
        "SenseChat-5": "sensenova",
        "qwen2.5-72b-instruct": "qwen",
        "qwen-7b": "qwen-legacy",
        "claude-sonnet-4-20250514": "claude",
        "gpt-4o": "openai",
        "o3-mini": "openai-reasoning",
        "gemini-2.5-pro": "gemini",
        "kimi-k2": "moonshot",
        "doubao-pro-32k": "doubao",
        "hunyuan-turbo": "hunyuan",
        "ernie-4.0": "ernie",
        "llama-3.1-70b-instruct": "llama",
    }
    for model, want in cases.items():
        got = profile_for(model).family
        check(f"{model} → {want}", got == want, f"实际 {got}")

    # ---------------- 二、未知模型不许崩 ----------------
    print("\n[2] 不认识的新模型：必须走保守默认，不许抛异常")
    for weird in ("", "   ", "some-new-model-2030", "公司自研-v1", "🙂"):
        try:
            p = profile_for(weird)
            ok = p.family == "unknown" and p.context_window > 0 and p.json_style
            check(f"未知模型 {weird!r} 有默认值", bool(ok), f"{p}")
        except Exception as exc:  # noqa: BLE001
            check(f"未知模型 {weird!r} 不许抛异常", False, repr(exc))

    # ---------------- 三、system 折叠：人格不许丢 ----------------
    print("\n[3] system 折叠：不支持 system 的模型，人格必须折进 user")
    legacy = profile_for("qwen-7b")
    check("qwen-7b 被判定为不支持 system", legacy.supports_system_role is False,
          f"实际 {legacy.supports_system_role}")

    msgs = [
        {"role": "system", "content": "你是AgentTeam。不用 emoji。"},
        {"role": "user", "content": "帮我查一下库存"},
    ]
    folded = normalize_messages(msgs, legacy)
    check("折叠后没有 system 角色",
          all(m.get("role") != "system" for m in folded),
          str([m.get("role") for m in folded]))
    check("折叠后仍只有一条 user", len(folded) == 1, f"{len(folded)} 条")
    body = str(folded[0].get("content") or "")
    check("人格内容没丢", "你是AgentTeam" in body, body[:80])
    check("原用户消息没丢", "帮我查一下库存" in body, body[:80])
    check("折叠顺序是人格在前", body.index("你是AgentTeam") < body.index("库存"), body[:80])

    # 支持 system 的模型不许乱折叠
    ds = profile_for("deepseek-chat")
    kept = normalize_messages(msgs, ds)
    check("支持 system 时保持两条",
          len(kept) == 2 and kept[0]["role"] == "system",
          str([m.get("role") for m in kept]))
    check("system 内容原样", kept[0]["content"] == "你是AgentTeam。不用 emoji。")

    # 没有 system 时不许凭空造
    plain = normalize_messages([{"role": "user", "content": "hi"}], legacy)
    check("没有 system 时不造假 system", len(plain) == 1 and plain[0]["role"] == "user")

    # 多模态内容里的 system 也要能折（只取文本部分，不能把图片块当字符串拼进去）
    mm = [{"role": "system", "content": [{"type": "text", "text": "规矩在这里"}]},
          {"role": "user", "content": [{"type": "text", "text": "看图"}]}]
    mmf = normalize_messages(mm, legacy)
    check("多模态 system 折叠只取文本",
          "规矩在这里" in str(mmf[0].get("content")), str(mmf[0].get("content"))[:80])

    # ---------------- 四、JSON 要法 ----------------
    print("\n[4] JSON 要法：按家族给，不该给的别给")
    check("DeepSeek 走原生", profile_for("deepseek-chat").json_style == JSONStyle.NATIVE)
    check("Claude 走提示词", profile_for("claude-sonnet-4").json_style == JSONStyle.PROMPT)
    check("Llama 自建走脆弱提示词",
          profile_for("llama-3.1-70b").json_style == JSONStyle.PROMPT_FRAGILE)
    check("Claude 不生成 JSON 指令（由调用方决定）" ,
          json_instruction(profile_for("claude-sonnet-4")) != "")
    check("原生 JSON 模型不生成提示词",
          json_instruction(profile_for("deepseek-chat")) == "")

    inst = json_instruction(profile_for("claude-sonnet-4"))
    for must in ("不要用 markdown", "尾逗号", "裸换行"):
        check(f"JSON 指令包含关键否定项：{must}", must in inst, inst[:100])

    # ---------------- 五、工具调用降级 ----------------
    print("\n[5] 工具调用：无原生支持时必须转成文本约定")
    tools = [{
        "type": "function",
        "function": {
            "name": "read_table",
            "description": "读表格",
            "parameters": {"properties": {"path": {"type": "string"}}},
        },
    }]
    native_tools, native_hint = normalize_tools(tools, profile_for("deepseek-chat"))
    check("原生模型原样透传", native_tools is not None and native_hint == "")

    prompt_tools, prompt_hint = normalize_tools(tools, profile_for("llama-3.1-70b"))
    check("自建模型不透传 tools", prompt_tools is None)
    check("自建模型给出工具说明", "read_table" in prompt_hint, prompt_hint[:80])
    check("工具说明带参数名", "path" in prompt_hint, prompt_hint[:120])
    check("工具说明给出输出协议", '"tool"' in prompt_hint, prompt_hint[:120])

    # 没有工具时不许编
    empty_tools, empty_hint = normalize_tools([], profile_for("llama-3.1-70b"))
    check("没有工具时不生成说明", empty_tools is None and empty_hint == "")

    # ---------------- 六、思考字段 ----------------
    print("\n[6] 思考字段：四个名字都要认，且不许重复拼")
    ds_p = profile_for("deepseek-chat")
    cl_p = profile_for("claude-sonnet-4")
    gm_p = profile_for("gemini-2.5-pro")

    check("DeepSeek 的 reasoning_content",
          extract_reasoning({"reasoning_content": "想一想"}, ds_p) == "想一想")
    check("Claude 的 thinking",
          extract_reasoning({"thinking": "考虑一下"}, cl_p) == "考虑一下")
    check("Gemini 的 thinking",
          extract_reasoning({"thinking": "算一下"}, gm_p) == "算一下")
    check("普通 reasoning 也能认",
          extract_reasoning({"reasoning": "推理"}, ds_p) == "推理")
    # 同时给两个字段时只取一个，不许拼两遍
    both = extract_reasoning({"reasoning_content": "AAA", "reasoning": "BBB"}, ds_p)
    check("同时给两个字段只取一个（不重复拼）", both == "AAA", both)
    check("块数组形式也能认",
          extract_reasoning({"thinking": [{"text": "块一"}, {"text": "块二"}]}, cl_p) == "块一块二")
    check("空 delta 返回空串", extract_reasoning({}, ds_p) == "")
    check("非 dict 返回空串", extract_reasoning("不是字典", ds_p) == "")

    # ---------------- 七、上下文窗口后缀 ----------------
    print("\n[7] 窗口后缀：id 里写了的要盖过家族默认")
    m128 = profile_for("moonshot-v1-128k")
    check("128k 后缀被识别", m128.context_window == 128 * 1024,
          f"实际 {m128.context_window}")
    m32 = profile_for("SenseChat-Turbo-32k")
    check("32k 后缀被识别", m32.context_window == 32 * 1024,
          f"实际 {m32.context_window}")
    # gpt-4 里的 4 不能被当成 4K
    g4 = profile_for("gpt-4")
    check("gpt-4 不被误读成 4K", g4.context_window > 4096,
          f"实际 {g4.context_window}")

    # ---------------- 八、温度区间 ----------------
    print("\n[8] 温度区间：Claude 上限 1.0，o 系列只认 1.0")
    check("Claude 上限是 1.0", profile_for("claude-sonnet-4").temp_range[1] == 1.0)
    check("o3 温度锁 1.0",
          profile_for("o3-mini").temp_range == (1.0, 1.0),
          str(profile_for("o3-mini").temp_range))
    check("DeepSeek 上限 2.0", profile_for("deepseek-chat").temp_range[1] == 2.0)

    # ---------------- 九、审计快照 ----------------
    print("\n[9] 审计快照：要能一眼看出各家差异")
    matrix = describe_matrix()
    for must in ("DeepSeek", "Claude", "未登记模型"):
        check(f"矩阵里包含 {must}", must in matrix)
    check("矩阵有多行", matrix.count("\n") >= 8, f"{matrix.count(chr(10))} 行")

    # ---------------- 汇总 ----------------
    print("\n" + "=" * 68)
    total = PASS + FAIL
    print(f"结果：通过 {PASS} / {total}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
    print("=" * 68)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
