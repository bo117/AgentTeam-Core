"""验证参数对回答质量的影响 —— 这套 skill 设计成不成立，就看这一跑

## 为什么这么测

同一个模型、同一个问题、同一温度，唯一变量是「给不给参数」。
如果两组回答差不多，说明 skill 这套东西没用；
如果差很多，说明参数是真的刚需，整套设计成立。

## 问题怎么选的

「8kg 工件、重心离法兰 500mm、能不能抓」——
这题的坑在于：**看负载 20kg 会觉得轻松，但重心 500mm 会撞上转矩和惯量上限。**
没有参数的人只能泛泛说"要看重心和惯量"，有参数的人能算出具体数字。

有参数的答案里应该出现：44 N·m（J5 允许转矩）、1.04 kg·m²（J5 允许惯量）、
以及「500mm 处 8kg 产生的力矩约 39 N·m」这类可验算的数。
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

KEY = ""
BASE = "https://www.moyu.cn/v1/chat/completions"
MODEL = "DeepSeek-V4.1-Flash-1017"

问题 = (
    "我有一台发那科 M-20iA，要抓一个 8kg 的工件，重心离法兰 500mm。"
    "能不能抓？需不需要降速或减载？给出判断和依据。"
)

技能目录 = Path(r"D:\Agent\wechat-desktop-agent\技能\发那科M-20iA")


def 调模型(system: str, user: str) -> str:
    body = json.dumps({
        "model": MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": 1200,
        "temperature": 0.3,
    }).encode()
    req = urllib.request.Request(
        BASE, data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + KEY})
    o = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with o.open(req, timeout=120) as r:
        d = json.loads(r.read())
    msg = d["choices"][0]["message"]
    return (msg.get("content") or "").strip() or (msg.get("reasoning_content") or "").strip()


def 摘要(文本: str) -> dict:
    """看关键数字在不在。"""
    关键 = {
        "提到 20kg 负载": "20" in 文本 and "kg" in 文本,
        "提到 44 或 44N·m 转矩": "44" in 文本,
        "提到 1.04 惯量": "1.04" in 文本,
        "算出力矩约 39": "39" in 文本,
        "提到降速/减载": any(k in 文本 for k in ("降速", "减载", "降低", "不能满速")),
        "字数": len(文本),
    }
    return 关键


def main() -> int:
    skill_md = (技能目录 / "SKILL.md").read_text(encoding="utf-8")
    参数 = (技能目录 / "参数.json").read_text(encoding="utf-8")

    print("=" * 64)
    print("A 组：不给任何参数（只有通用知识）")
    print("=" * 64)
    a = 调模型("你是一名机器人应用工程师。回答要具体、给结论。", 问题)
    print(a[:1400])
    print()

    print("=" * 64)
    print("B 组：给 SKILL.md + 参数.json")
    print("=" * 64)
    b = 调模型(
        "你是一名机器人应用工程师。下面是这台设备的实测参数，回答必须基于它。\n\n"
        + skill_md + "\n\n=== 完整参数 ===\n" + 参数,
        问题)
    print(b[:1400])
    print()

    print("=" * 64)
    print("对比")
    print("=" * 64)
    sa, sb = 摘要(a), 摘要(b)
    for k in sa:
        if k == "字数":
            print(f"  {k:22} A={sa[k]:5}   B={sb[k]:5}")
        else:
            print(f"  {k:22} A={'有' if sa[k] else '无':4}   B={'有' if sb[k] else '无'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
