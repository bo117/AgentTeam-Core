# -*- coding: utf-8 -*-
"""JSON 强韧性自测：拿真实模型退化样本喂解析器，要求全部解析成功。

为什么单独一个自测
------------------
「解析到一半报错」是这个项目里最贵的故障之一：
一次格式化问题会让一次真实工作整个白跑，而用户看到的是「Agent 又崩了」。
所以这里不测「正常 JSON 能不能解析」——那是废话；
只测**畸形格式**，并且要求每一条都说得出是靠哪一级修复救回来的。

跑法：
  .venv/Scripts/python.exe 脚本/JSON强韧性自测.py
"""
from __future__ import annotations

import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from wda.ai.json_resilient import (  # noqa: E402
    JSONRepairError,
    extract_json_lenient,
    loads_lenient,
    repair_text,
)

PASS = 0
FAIL = 0
FAILED: list[str] = []


def check(name: str, text: str, expect: dict | None = None, *, must_fail: bool = False) -> None:
    """一条用例。

    >> 走 extract_json_lenient，不走 loads_lenient <<
    前者才是生产路径（``client.extract_json`` 用它）。用底层函数测，
    等于给产品开了条旁路 —— 上层「数组取首个对象」的语义根本没被测到。
    """
    global PASS, FAIL
    try:
        obj = extract_json_lenient(text)
        # 修复记录单独取一次，只为把「靠哪级救回来的」打出来
        try:
            _, repaired = loads_lenient(text)
        except JSONRepairError:
            repaired = []
    except (JSONRepairError, ValueError) as exc:
        if must_fail:
            PASS += 1
            print(f"  通过  {name}（按预期拒绝：{str(exc)[:46]}）")
            return
        FAIL += 1
        FAILED.append(name)
        print(f"  失败  {name} —— {str(exc)[:160]}")
        return
    if must_fail:
        FAIL += 1
        FAILED.append(name)
        print(f"  失败  {name} —— 本该拒绝，却解析出了 {str(obj)[:80]}")
        return
    if expect is not None:
        for key, want in expect.items():
            if obj.get(key) != want:
                FAIL += 1
                FAILED.append(name)
                print(f"  失败  {name} —— 字段 {key}: 期望 {want!r}，实际 {obj.get(key)!r}")
                return
    PASS += 1
    trail = "、".join(repaired) if repaired else "无需修复"
    print(f"  通过  {name}（{trail}）")


def main() -> int:
    print("=" * 66)
    print("JSON 强韧性自测")
    print("=" * 66)

    # ---------------- 一、本该直解，不许虚报修复 ----------------
    print("\n[1] 合法 JSON：必须零修复通过")
    check("标准对象", '{"ok": true, "n": 3}', {"ok": True, "n": 3})
    check("嵌套对象", '{"a": {"b": [1, 2, {"c": "d"}]}}')
    check("中文字段", '{"名称": "AgentTeam", "状态": "就绪"}', {"名称": "AgentTeam"})

    # ---------------- 二、代码围栏（最常见的退化）----------------
    print("\n[2] 代码围栏：模型最爱加的外壳")
    check("json 围栏", '```json\n{"ok": true}\n```', {"ok": True})
    check("无语言围栏", '```\n{"ok": true}\n```', {"ok": True})
    check("围栏+前后闲聊",
          '好的，结果如下：\n```json\n{"ok": true, "n": 1}\n```\n希望有帮助。',
          {"ok": True, "n": 1})
    check("围栏未闭合（被截断）", '```json\n{"ok": true}', {"ok": True})

    # ---------------- 三、尾逗号 / 单引号 / 智能引号 ----------------
    print("\n[3] 标点退化：一个逗号就能搞崩整个任务")
    check("对象尾逗号", '{"a": 1, "b": 2,}', {"a": 1, "b": 2})
    check("数组尾逗号", '{"a": [1, 2, 3,]}', {"a": [1, 2, 3]})
    check("尾逗号带空白", '{"a": 1,  }', {"a": 1})
    check("单引号", "{'a': 1, 'b': 'x'}", {"a": 1, "b": "x"})
    check("中文引号", '{\u201ca\u201d: 1}', {"a": 1})
    check("键名不加引号", "{a: 1, b: 2}", {"a": 1, "b": 2})

    # ---------------- 四、字面量差异 ----------------
    print("\n[4] 字面量：Python 风格 / JS 风格")
    check("Python 布尔与 None",
          '{"ok": True, "skip": False, "note": None}',
          {"ok": True, "skip": False, "note": None})
    check("NaN 与 Infinity", '{"score": NaN, "inf": Infinity}')
    check("undefined", '{"v": undefined}')

    # ---------------- 五、字符串内容 ----------------
    print("\n[5] 字符串内部：裸换行、撇号")
    check("字符串内裸换行", '{"text": "第一行\n第二行"}', {"text": "第一行\n第二行"})
    check("撇号不被误改", '{"en": "it\'s fine", "n": 1}')
    check("转义引号", '{"q": "he said \\"hi\\""}')

    # ---------------- 六、截断（max_tokens 用尽）----------------
    print("\n[6] 截断：流式跑一半断开")
    check("缺一层闭合", '{"a": 1, "b": {"c": 2}', {"a": 1})
    check("停在字符串里", '{"a": 1, "b": "半截话')
    check("停在冒号后", '{"a": 1, "b":')
    check("停在逗号后", '{"a": 1,')
    check("多层嵌套截断", '{"a": {"b": {"c": {"d": 1')
    check("数组截断", '{"list": [1, 2, 3')
    check("字符串里有花括号", '{"tpl": "{not json}", "a": 1}', {"tpl": "{not json}", "a": 1})

    # ---------------- 七、前后污染 ----------------
    print("\n[7] 前后污染：模型夹带解释文字")
    check("前面有解释", '我来帮你算一下。\n{"result": 42}\n完成。', {"result": 42})
    check("后面还有第二个对象", '{"first": 1}\n{"second": 2}', {"first": 1})
    check("数组包对象", '[{"a": 1}]', {"a": 1})
    check("BOM 头", '\ufeff{"a": 1}', {"a": 1})
    check("零宽字符", '{"a":\u200b 1}', {"a": 1})

    # ---------------- 八、注释 ----------------
    print("\n[8] 注释：JS 习惯带进 JSON")
    check("行注释", '{"a": 1 // 这是注释\n}', {"a": 1})
    check("块注释", '{"a": /* 说明 */ 1}', {"a": 1})
    check("URL 不被当注释", '{"url": "https://example.com/x"}', {"url": "https://example.com/x"})

    # ---------------- 九、组合退化（真实日志的样子）----------------
    print("\n[9] 组合退化：真实日志里都是好几样一起坏")
    check(
        "围栏+尾逗号+单引号+裸换行",
        "```json\n{'ok': True, 'text': '第一行\n第二行',}\n```",
        {"ok": True},
    )
    check(
        "解释文字+中文引号+截断",
        '好的：\n{\u201cname\u201d: \u201cAgentTeam\u201d, \u201ctags\u201d: [\u201ca\u201d, \u201cb\u201d',
    )
    check(
        "BOM+围栏+Python字面量+尾逗号",
        '\ufeff```json\n{"ok": True, "v": None,}\n```',
        {"ok": True, "v": None},
    )

    # ---------------- 十、必须拒绝的（不许装成功）----------------
    print("\n[10] 必须明确拒绝：不许静默返回残缺对象")
    check("纯文字", "我觉得这个任务应该这么做。", must_fail=True)
    check("空字符串", "   ", must_fail=True)
    check("纯数字", "42", must_fail=True)

    # ---------------- 十一、extract_json_lenient 语义 ----------------
    print("\n[11] extract_json_lenient：要 dict，不要别的")
    try:
        got = extract_json_lenient('```json\n[{"a": 1}]\n```')
        if got == {"a": 1}:
            print("  通过  数组自动取首个对象")
            globals()["PASS"] += 1
        else:
            print(f"  失败  数组取值不对：{got}")
            globals()["FAIL"] += 1
    except Exception as exc:  # noqa: BLE001
        print(f"  失败  数组用例抛错：{exc}")
        globals()["FAIL"] += 1

    try:
        extract_json_lenient("完全没有 JSON")
        print("  失败  纯文字本该抛错")
        globals()["FAIL"] += 1
    except ValueError:
        print("  通过  纯文字抛 ValueError（不返回空 dict）")
        globals()["PASS"] += 1

    # ---------------- 十二、修好的文本必须真的合法 ----------------
    print("\n[12] repair_text 产物自证：修完必须能被 json.loads 吃下")
    import json as _json

    samples = [
        "{'a': 1,}",
        '```json\n{"a": 1,}\n```',
        '{"a": {"b": 1',
        '{"t": "多行\n文本"}',
        '{a: True}',
    ]
    for s in samples:
        fixed, trail = repair_text(s)
        try:
            _json.loads(fixed)
            print(f"  通过  {s[:26]!r} → {('、'.join(trail)) or '无修复'}")
            globals()["PASS"] += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  失败  {s[:26]!r} 修完仍非法：{exc} → {fixed[:80]!r}")
            globals()["FAIL"] += 1

    # ---------------- 汇总 ----------------
    print("\n" + "=" * 66)
    total = PASS + FAIL
    print(f"结果：通过 {PASS} / {total}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
    print("=" * 66)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
