"""提示词优化器 —— 技能的实际执行部分。

方法论来自 linshenkx/prompt-optimizer（GitHub 19k star，MIT 协议）：
把一段粗糙的提示词按五个维度重构 —— 角色定义、任务拆解、输出约束、
上下文注入、示例引导。

那是个 TypeScript + Vue 的 Web 应用，装不进 Python 项目，
所以这里用本项目自己的模型复刻它的核心能力。

技能契约：定义 ``run(args)``。可以是同步也可以是异步，调用方都支持。
``args`` 由上层塞进来：
    text    用户这条消息的全文
    query   触发词之后的部分（真正要优化的内容）
    uid     用户标识
    space   当前空间
"""

from __future__ import annotations

#: 优化器的元提示词。
#:
#: 写这个 prompt 的时候有两条约束：
#:   1. 输出必须**稳定可比** —— 每次都按同一套结构走，
#:      否则用户没法判断「改了之后到底变好了没有」
#:   2. 必须**解释改动理由** —— 只给结果的话，用户下次还得来问你
_OPTIMIZE_SYSTEM = """你是一个提示词工程师。用户会给你一段原始的提示词，
你把它重构成结构更清晰的版本，并解释每一处改动为什么这么做。

## 重构维度（五选N，不是每条都必须加）

1. **角色定义** —— 原文没说「你是谁」时补上：身份、专业领域、能力边界。
   例：「帮我改代码」→「你是一位有十年经验的 Python 后端工程师」
2. **任务拆解** —— 原文一句话塞了多件事时，拆成有序步骤。
   例：「分析这份报告」→ 具体的分析步骤链
3. **输出约束** —— 补上格式、长度、语气，以及明确的**禁止项**。
   例：「不要用 emoji」「结论放在第一句」「超过 500 字就分点」
4. **上下文注入** —— 补上模型需要但用户没说的背景。
   例：技术栈、目标读者、使用场景、已有的约束条件
5. **示例引导** —— 输出格式复杂时，给一个 Few-shot 范例

## 铁律

- **不要为了变长而变长**。原文已经清楚的句子就保留，别换同义词凑字数。
- **不要凭空发明需求**。用户没提到的东西，只能以「可选补充」的形式提示，
  不能直接写进优化后的提示词当成确定要求。
- **保持原意**。优化的目标是让模型更准确理解，不是改变用户想要的东西。
- 如果原文已经足够好，就直说「这条已经写得挺清楚，只建议补一处」。

## 输出格式（严格照这个来）

第一段用 markdown 代码块给出**优化后的完整提示词**，用户可以直接复制。
代码块之外，用编号列出改动：

1. **改动点** —— 一句话说明改了什么、为什么
2. ...

最后一句话说明这条提示词的适用场景。不要写结尾客套话。
"""

#: 没有模型时的兜底 —— 给一份自查清单，虽然不如模型优化，但比不回答强
_OFFLINE_FALLBACK = """现在没有可用的模型，没法做智能优化。不过你可以拿这五条自查一遍：

  1. 角色   有没有说清「你是谁、擅长什么」
  2. 任务   一句话里是不是塞了好几件事，能不能拆成步骤
  3. 约束   有没有说清格式、长度，以及明确不要什么
  4. 背景   模型不知道的信息（技术栈、目标读者、场合）补了吗
  5. 示例   输出格式复杂的话，给一个范例比描述十句都管用

把 `config/config.yaml` 的 `ai.api_key` 填上，就能用真正的优化了。"""


async def run(args: dict) -> str:
    text = (args.get("query") or "").strip()
    if not text:
        text = _extract_from_full(args.get("text") or "")

    if not text:
        return (
            "要优化哪段提示词？\n\n"
            "两种说法都行：\n"
            "  ▸ 优化提示词 你是一个助手，帮我分析数据\n"
            "  ▸ 先把内容发给我，再说「优化这段」"
        )

    from wda.ai import get_ai

    ai = get_ai()
    if not ai.endpoint.ready:
        return _OFFLINE_FALLBACK

    messages = [
        {"role": "system", "content": _OPTIMIZE_SYSTEM},
        {"role": "user", "content": f"要优化的提示词：\n\n{text}"},
    ]

    try:
        res = await ai.chat(messages, temperature=0.3, max_tokens=2048)
    except Exception as exc:  # noqa: BLE001
        return f"优化失败：{exc}\n\n（可以先按五维度自查：角色 / 任务 / 约束 / 背景 / 示例）"

    body = (res.text or "").strip()
    if not body:
        return _OFFLINE_FALLBACK

    header = f"优化完成    {res.model}    {res.latency * 1000:.0f}ms"
    return f"{header}\n\n{body}"


def _extract_from_full(text: str) -> str:
    """用户没说「优化提示词」而是直接贴内容时，尽量把正文抠出来。"""
    text = (text or "").strip()
    if not text or len(text) < 8:
        return ""

    # 去掉常见的开场白
    for prefix in ("优化这段提示词", "优化提示词", "帮我改提示词", "润色提示词", "优化一下这个提示词"):
        if text.startswith(prefix):
            rest = text[len(prefix):].lstrip(" ：:，,")
            if rest:
                return rest

    # 整段贴进来的情况：太短的不当提示词
    if len(text) >= 20 and ("你" in text or "帮我" in text or "请" in text or "。" in text):
        return text
    return ""
