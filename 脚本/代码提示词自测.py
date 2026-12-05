"""代码提示词自测 —— 盯住「它到底被教了什么」

## 为什么需要这个

用户 2026-10-13 说「coding 能力我不满意」，并选了三个方向：
写出来的代码质量差 / 工作习惯差 / 分不清环境问题和代码问题。

查下来的根因：**提示词只有 395/1280/560 字符**，
教的全���工作纪律（先看再改、要验证），**没教任何 coding 本事**。

提示词这种东西的失败模式特别隐蔽：
- 删掉一段，代码照样能跑，测试照样全绿
- 三个月后没人记得那段为什么加过
- 然后它慢慢变薄，能力慢慢退化，没人发现

所以这里断言**具体内容**，而不是「提示词存在」。
删掉「环境问题」那张表，这套测试立刻红。

跑法： .venv/Scripts/python.exe 脚本/代码提示词自测.py
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.coding import prompts  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail and not ok else ""))


# ===========================================================================
print("---- 1. 体量不能被改薄 ----")
# 2026-07-10 的实测值：PLANNER 395 / CODER 1280 / REVIEWER 560
# 现在是：820 / 2085 / 895
for name, floor in (("PLANNER", 700), ("CODER", 1900), ("REVIEWER", 800)):
    v = getattr(prompts, name)
    check(f"{name} 不少于 {floor} 字符", len(v) >= floor,
          f"实际 {len(v)} 字符 —— 内容被改薄了")
    check(f"{name} 篇幅合理（别膨胀到 8000+）", len(v) < 8000,
          f"实际 {len(v)} 字符，太长会挤占上下文")

# ===========================================================================
print("\n---- 2. CODER 必须教「分清环境问题和代码问题」----")
c = prompts.CODER
check("有「判断失败」这一节", "判断失败" in c)
check("给了具体的环境报错特征", "No module named" in c)
check("明确说这种情况别改代码", "别改代码" in c)
check("给了可操作的三步判断法",
      "1. **报错说的位置" in c and "2. **报错类型" in c and "3. **同样的命令" in c)
check("列了容易误判的报错类型",
      "Permission denied" in c and "AssertionError" in c)
check("教它拿不准就说不确定", "明说「我不确定" in c)

# >> 这条最重要：引擎有判断，模型看不见 <<
check("注入的环境诊断表存在", hasattr(prompts, "ENV_DIAGNOSIS"))
env = getattr(prompts, "ENV_DIAGNOSIS", "")
check("环境诊断表也提到 No module named", "No module named" in env)
check("环境诊断表给了「不要改代码」的明确指示",
      # >> 措辞随判据演进过 <<：旧版是「绝对不要改代码」（当时把
      # permission denied 一律当环境问题，判错了），后来引擎改成
      # permission denied 不判为环境失败，指示也随事实改了。
      # 这里只锁**语义方向**：命中这些特征时不要急着改代码，
      # 而不是锁某一句原文。
      ("不要急着改代码" in env) or ("绝对不要改代码" in env),
      "命中环境特征就改代码，是这个项目反复出现的失败模式")
check("环境诊断表解释了退出码 125/124",
      "125" in env and "124" in env,
      "这两个是引擎特有的代码，模型不认识就不知道意味着什么")

# >> 别锁段落标题的字面量 <<
# 这条自测曾经断言标题里有「环境问题速查」，后来那段标题被改成
# 「验证失败时，先分清「环境」还是「代码」」（内容更准），断言就红了 ——
# 红了就有人会去改实现把标题改回去，把好文案迁就旧断言。
# 锚点改成**独有内容**：这张表里的「退出码 125」在别处不会出现。
ENV_ANCHOR = "退出码 125"

built = prompts.build_system("项目结构", "工具说明")
check("环境诊断进了系统提示词", ENV_ANCHOR in built)
check("系统提示词顺序：档案 → CODER → 环境诊断 → 项目 → 工具",
      built.index(ENV_ANCHOR) > built.index("铁律")
      and built.index(ENV_ANCHOR) < built.index("项目结构"),
      "环境诊断要靠前 —— 靠后权重低，模型会忽略")

# ===========================================================================
print("\n---- 3. CODER 必须教「读项目」和「代码质量」----")
check("教了动手前要读透", "动手前" in c and "谁调用它" in c)
check("教了 follow 调用方（改了签名会坏）", "调用方" in c)
check("教了找现成机制而不是新写一套", "现成机制" in c)
check("教了贴着原项目风格写", "风格" in c and "跟着现有代码走" in c)
check("教了注释写为什么不写做了什么",
      "写「为什么」" in c and "写「做了什么」" in c)
check("禁止加没被要求的防御代码", "不要加没被要求的防御代码" in c or "不要写没被要求的兜底" in c)

# ===========================================================================
print("\n---- 4. PLANNER 必须教「怎么读陌生项目」----")
p = prompts.PLANNER
check("有读项目的顺序", "读项目的顺序" in p)
check("教了从入口看起", "看入口" in p)
check("教了看测试（测试是对行为的正式说明）",
      "测试是这个项目" in p)
check("教了优先跑现成测试而不是自己发明验证", "现成的" in p or "已经有什么测试" in p)
check("教了先找现成机制别新写一套", "现成机制" in p)

# ===========================================================================
print("\n---- 5. REVIEWER 必须能抓「把环境问题当代码问题」----")
r = prompts.REVIEWER
check("这一类被列入审查清单", "把环境问题当成代码问题改了" in r)
check("给了识别特征", "No module named" in r)
check("说了哪怕测试过了也要指出来", "哪怕测试恰好过了" in r,
      "这类改动隐蔽，普通检查抓不到")
check("教了看改动和报错位置对不对得上", "位置" in r and "对不对得上" in r)
check("新增了「有测试不跑等于没验证」", "等于没验证" in r)

# ===========================================================================
print("\n---- 6. 不能把纪律丢掉（加内容不是替换）----")
# >> 断言文字要和提示词实际措辞对齐 <<
# 第一版写「验证失败就不许调 done」，提示词里实际是「验证没过」——
# 断言红着但内容在位。这种红会消耗信任，然后被忽略。
for k in ("看到真实文件内容之前不要动笔", "不要顺手重构", "报错原文照贴",
          "验证没过就不许调 done"):
    check(f"保留了铁律：{k[:12]}", k in c)
check("PLANNER 保留了「改动面越小越安全」", "改动面越小越安全" in p)
check("REVIEWER 保留了「宁可判 false」", "宁可判 false" in r)
check("REVIEWER 也说了别硬找问题（别让流程空转）", "流程空转" in r)

# ===========================================================================
print("\n---- 7. build_system 的拼接没坏 ----")
built2 = prompts.build_system("REPO_MAP", "TOOL_SPEC",
                             extra="EXTRA", profile="PROFILE")
for seg in ("PROFILE", ENV_ANCHOR, "REPO_MAP", "TOOL_SPEC", "EXTRA"):
    check(f"系统提示词含 {seg}", seg in built2)
built3 = prompts.build_system("R", "T")
check("不传 extra 也不会崩", "R" in built3 and "T" in built3)
check("不传 profile 也不会崩", "PROFILE" not in built3)

# ===========================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)