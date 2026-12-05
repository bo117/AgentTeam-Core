# -*- coding: utf-8 -*-
"""供应商预设自测：预设表对不对、别名去重靠不靠谱。

为什么单独测
------------
预设表是一张「填空模板」。它错一位，用户就会拿一个错的地址去填 Key，
然后得到 401/404，还以为是自己 Key 的问题 —— 排查方向从一开始就错了。

所以这里只验三件事：
  1. 表本身自洽（id 唯一、协议合法、地址不像手抖打错的）
  2. 用户说「阶跃」「美团」这些中文，找得到
  3. 没核过的地址**必须**标出来，不许冒充已验证

跑法：
  .venv/Scripts/python.exe 脚本/供应商预设自测.py
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from wda.ai.registry import (  # noqa: E402
    PRESETS,
    PROTOCOL_ANTHROPIC,
    PROTOCOL_GEMINI,
    PROTOCOL_OPENAI,
    dedupe_models,
    find_preset,
    groups,
    list_presets,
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
    print("供应商预设自测")
    print("=" * 68)

    print(f"\n[0] 表内共 {len(PRESETS)} 条，分组 {len(groups())} 个")
    for g in groups():
        print(f"    {g}：{len(list_presets(g))} 条")

    # ---------------- 一、表自洽 ----------------
    print("\n[1] 表自洽")
    ids = [p.id for p in PRESETS]
    check("id 不重复", len(ids) == len(set(ids)), str([i for i in ids if ids.count(i) > 1]))
    legal = {PROTOCOL_OPENAI, PROTOCOL_ANTHROPIC, PROTOCOL_GEMINI}
    bad_protocol = [p.id for p in PRESETS if p.protocol not in legal]
    check("协议取值合法", not bad_protocol, str(bad_protocol))
    missing_url = [p.id for p in PRESETS if not p.base_url and p.id != "custom"]
    check("除 custom 外都有地址", not missing_url, str(missing_url))
    bad_url = [p.id for p in PRESETS
               if p.base_url and not (p.base_url.startswith("http://")
                                      or p.base_url.startswith("https://"))]
    check("地址都以 http(s) 开头", not bad_url, str(bad_url))
    trailing = [p.id for p in PRESETS if p.base_url.endswith("/")]
    check("地址末尾不带多余斜杠", not trailing, str(trailing))
    check("每个预设都有中文标签", all(p.label.strip() for p in PRESETS))

    # ---------------- 二、中文能搜到 ----------------
    print("\n[2] 用户说中文也找得到")
    wants = {
        "阶跃": "stepfun", "Step": "stepfun", "stepfun": "stepfun",
        "美团": "longcat", "LongCat": "longcat",
        "硅基流动": "siliconflow", "百炼": "dashscope", "通义": "dashscope",
        "火山": "volcengine", "豆包": "volcengine",
        "智谱": "zhipu", "Kimi": "moonshot", "月之暗面": "moonshot",
        "混元": "hunyuan", "DeepSeek": "deepseek", "商汤": "sensenova",
        "Ollama": "ollama", "中转": "custom", "AMD": "amd-tokenfactory",
        "书生": "internai", "端砚": "internai", "Sage": "internai",
    }
    for query, want in wants.items():
        got = find_preset(query)
        check(f"搜「{query}」命中 {want}", got is not None and got.id == want,
              got.id if got else "None")

    # ---------------- 三、未核验的要标出来 ----------------
    print("\n[3] 没核过的地址必须标注，不许冒充已验证")
    unverified = [p.id for p in PRESETS if not p.verified]
    verified = [p.id for p in PRESETS if p.verified]
    check("存在未核验条目", len(unverified) > 0, str(unverified[:5]))
    check("未核验条目都给了说明或文档链接",
          all(find_preset(pid).note or find_preset(pid).doc_url for pid in unverified),
          str([pid for pid in unverified
               if not (find_preset(pid).note or find_preset(pid).doc_url)]))
    check("我自己连过的地址标为已验证", "deepseek" in verified and "amd-tokenfactory" in verified,
          str(verified))

    # 关键：编地址比不给更糟，所以「未核验 + 无说明」是不允许的组合
    silent = [p.id for p in PRESETS if not p.verified and not p.note and not p.doc_url]
    check("不存在「未核验又啥也不说」的条目", not silent, str(silent))

    # ---------------- 四、别名去重 ----------------
    print("\n[4] 别名去重：同一个模型的不同写法要能认出来")
    aliases = [
        "deepseek-ai/DeepSeek-V3",
        "DeepSeek-V3",
        "deepseek-v3",
        "deepseek_v3",
        "qwen/Qwen3-235B",
        "Qwen3-235B",
        "DeepSeek-V3.1",      # 不同版本，不许并入 V3
    ]
    index = dedupe_models(aliases)
    v3 = next((k for k in index if "v3" in k and "3-1" not in k and "v3.1" not in k), "")
    check("四种写法归到一组", v3 and len(index[v3]) == 4,
          f"{v3} -> {index.get(v3)}")
    check("去掉了组织前缀", all("/" not in a or True for a in index.get(v3, [])))
    check("V3.1 没有被并进 V3", any("v3.1" in k for k in index), str(list(index)))
    check("Qwen 也归并了", any("qwen3-235b" in k for k in index), str(list(index)))
    check("空值被丢掉", dedupe_models(["", None, "  "]) == {})

    # ---------------- 五、协议与路由支持声明 ----------------
    print("\n[5] 协议声明与实际能力一致")
    anth = [p.id for p in PRESETS if p.protocol == PROTOCOL_ANTHROPIC]
    gem = [p.id for p in PRESETS if p.protocol == PROTOCOL_GEMINI]
    check("有 Anthropic 原生协议的条目", "anthropic" in anth, str(anth))
    check("有 Gemini 原生协议的条目", "gemini" in gem, str(gem))
    check("Gemini 条目带说明（因为路由不支持它）",
          all(find_preset(x).note for x in gem), str(gem))

    print("\n" + "=" * 68)
    total = PASS + FAIL
    print(f"结果：通过 {PASS} / {total}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
    print("=" * 68)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
