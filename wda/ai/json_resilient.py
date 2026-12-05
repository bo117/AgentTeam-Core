"""模型输出的强韧性 JSON 提取。

为什么需要它
------------
不同厂商的模型（DeepSeek、商汤、Grok、Claude、Qwen、GLM…）在「返回 JSON」
这件事上没有统一口径。实测见过下面这些，全都真实存在于生产日志里：

  1. ```json ... ``` 围栏，前后还带一句「好的，这是结果：」
  2. 结尾多了逗号             {"a": 1,}
  3. 单引号当双引号           {'a': 1}
  4. 中文智能引号             {“a”: 1}
  5. Python 字面量            {"ok": True, "v": None}
  6. NaN / Infinity           {"score": NaN}
  7. 字符串里有裸换行         {"text": "第一行
                             第二行"}
  8. 被 max_tokens 截断       {"a": 1, "b": {"c": 2
  9. 前后粘着闲聊文字         「下面是结果 {"a":1} 希望有帮助」
 10. BOM 头、\r\n、零宽字符
 11. // 或 /* */ 注释
 12. 数组包着对象            [{"a": 1}]

旧实现只做三件事：直解 → 去围栏 → 取首尾花括号。上面 12 种里能扛住 4 种，
剩下 8 种直接抛异常。症状是「解析到一半报错」，而用户看到的是
Agent 整个任务失败 —— 一次格式化问题让一次真实工作白跑。

设计取舍
--------
**先纯解析，再逐级修复。** 不做「猜字段」，不补语义 —— 只把文本修成合法 JSON。
每一级修复都记在返回的列表里，调用方能知道「这次是靠哪一级救回来的」，
而不是悄悄把一个半残对象当成功结果用。这一点很重要：
**静默返回一个缺字段的对象，比直接抛错更危险。**
"""

from __future__ import annotations

import json
import re
from typing import Any

__all__ = [
    "JSONRepairError",
    "extract_json_lenient",
    "loads_lenient",
    "repair_text",
]


class JSONRepairError(ValueError):
    """所有修复手段都试过仍然不是 JSON。"""


# BOM、零宽字符 —— 模型从网页复制内容时常带
_INVISIBLE = dict.fromkeys(map(ord, "\ufeff\u200b\u200c\u200d\u2060"), None)

_FENCE = re.compile(r"```[a-zA-Z0-9_+.\-]*[ \t]*\r?\n?(.*?)(?:```|$)", re.DOTALL)

# 键名不加引号：{a: 1} / { a : 1 }
_BARE_KEY = re.compile(r'([{,]\s*)([A-Za-z_$][A-Za-z0-9_$]*)(\s*:)')

# 行注释 // ...  与块注释 /* ... */
_LINE_COMMENT = re.compile(r"(?<![:\\])//[^\n\r]*")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)

# Python / JS 字面量
_PY_LITERALS = (
    (re.compile(r"(?<![\w\"'])\bTrue\b"), "true"),
    (re.compile(r"(?<![\w\"'])\bFalse\b"), "false"),
    (re.compile(r"(?<![\w\"'])\bNone\b"), "null"),
    (re.compile(r"(?<![\w\"'])\bundefined\b"), "null"),
    (re.compile(r"(?<![\w\"'])\bNaN\b"), "null"),
    (re.compile(r"(?<![\w\"'])-?Infinity\b"), "null"),
)

# 中文 / 全角引号
_SMART_QUOTES = {
    "\u201c": '"', "\u201d": '"',   # “ ”
    "\u2018": "'", "\u2019": "'",   # ‘ ’
    "\uff02": '"', "\uff07": "'",   # ＂ ＇
}


def _strip_invisible(text: str) -> str:
    return text.translate(_INVISIBLE)


def _unwrap_fence(text: str) -> tuple[str, bool]:
    """把 ```json ... ``` 剥出来。模型经常在围栏前后加话。"""
    m = _FENCE.search(text)
    if m and m.group(1).strip():
        return m.group(1).strip(), True
    return text, False


def _slice_object(text: str) -> tuple[str, bool]:
    """从一坨文字里切出最像 JSON 对象/数组的那一段。

    先找 ``{``，找不到再找 ``[``。找到起点后**不用 rfind 找收尾**——
    被截断的输出没有收尾括号，rfind 会返回 -1 或者切到别的对象上。
    正确做法是从起点做一次括号配对扫描，扫到哪算哪。
    """
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        if start == -1:
            continue
        depth = 0
        in_string: str | None = None
        escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_string:
                    in_string = None
                continue
            if ch in ('"', "'"):
                in_string = ch
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    return text[start : i + 1], start != 0 or i + 1 != len(text)
        # 没配平 —— 说明被截断了，把剩下全给它
        return text[start:], True
    return text, False


def _drop_comments(text: str) -> tuple[str, bool]:
    new = _BLOCK_COMMENT.sub("", text)
    new = _LINE_COMMENT.sub("", new)
    return new, new != text


def _normalize_quotes(text: str) -> tuple[str, bool]:
    changed = False
    for src, dst in _SMART_QUOTES.items():
        if src in text:
            text = text.replace(src, dst)
            changed = True
    return text, changed


def _normalize_literals(text: str) -> tuple[str, bool]:
    changed = False
    for pattern, repl in _PY_LITERALS:
        new = pattern.sub(repl, text)
        if new != text:
            text = new
            changed = True
    return text, changed


def _quote_bare_keys(text: str) -> tuple[str, bool]:
    new = _BARE_KEY.sub(r'\1"\2"\3', text)
    return new, new != text


def _single_to_double(text: str) -> tuple[str, bool]:
    """把单引号串改成双引号串。

    只在**单引号数量多于双引号**时才做 —— 否则会把
    ``{"en": "it's fine"}`` 里的撇号改成双引号，直接把结构搞坏。
    判据粗糙但方向对；真改错了下面还有 json.loads 兜着，
    不会静默产出一个错对象。
    """
    if text.count("'") <= text.count('"'):
        return text, False
    out: list[str] = []
    in_double = False
    in_single = False
    escaped = False
    for ch in text:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if ch == "\\":
            out.append(ch)
            escaped = True
            continue
        if in_single:
            if ch == "'":
                out.append('"')
                in_single = False
            elif ch == '"':
                out.append('\\"')
            else:
                out.append(ch)
            continue
        if in_double:
            if ch == '"':
                out.append(ch)
                in_double = False
            else:
                out.append(ch)
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
        elif ch == "'":
            in_single = True
            out.append('"')
        else:
            out.append(ch)
    return "".join(out), True


def _escape_raw_newlines(text: str) -> tuple[str, bool]:
    """字符串内部的裸换行转成 \\n —— 模型写多行文本时几乎必犯。"""
    out: list[str] = []
    in_string: str | None = None
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
                out.append(ch)
                continue
            if ch == "\\":
                escaped = True
                out.append(ch)
                continue
            if ch == in_string:
                in_string = None
                out.append(ch)
                continue
            if ch in "\r\n":
                out.append("\\n")
                continue
            out.append(ch)
            continue
        if ch in ('"', "'"):
            in_string = ch
        out.append(ch)
    new = "".join(out)
    return new, new != text


def _drop_trailing_commas(text: str) -> tuple[str, bool]:
    """去掉 } 或 ] 前面的逗号。必须是字符串外的才算。

    >> 这里踩过一个「只在某些输入上才炸」的坑 <<
    第一版记下逗号位置后**不重置**：`{"a": 1, "b": 2}` 里第一个逗号的位置
    会一直留着，走到 `}` 时把**前面那个正常的分隔逗号**删掉，产出一句
    `{"a": 1 "b": 2}` —— 而它只在「逗号后面不是另一个逗号」时出错，
    所以 `{"a":1,}` 这种用例反而是绿的。这是最坏的一类 bug：
    **测试挑着输入才红，真实数据必崩。**
    正确做法：见到任何非空白、非逗号的字符就作废上一个逗号候选。
    """
    out: list[str] = []
    in_string: str | None = None
    escaped = False
    last_comma_at = -1
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_string:
                in_string = None
            out.append(ch)
            # 字符串里的逗号不是分隔符，不能当候选
            continue
        if ch in ('"', "'"):
            in_string = ch
            out.append(ch)
            # 这里不动 last_comma_at：`{"a": 1, }` 的逗号在字符串外，
            # 后面紧跟的引号属于**下一个键**，说明那个逗号本来就该删。
            continue
        if ch in " \t\r\n":
            # 空白不重置候选 —— `{"a": 1,  }` 也常见
            out.append(ch)
            continue
        if ch == ",":
            last_comma_at = len(out)
            out.append(ch)
            continue
        # 任何别的字符（值、冒号、开括号）都说明上一个逗号是正常分隔符
        if ch in "}]" and last_comma_at != -1:
            del out[last_comma_at]
            last_comma_at = -1
        elif ch not in "}]":
            last_comma_at = -1
        out.append(ch)
    new = "".join(out)
    return new, new != text


def _close_unbalanced(text: str) -> tuple[str, bool]:
    """补上被截断时缺的收尾括号。

    不能只数 ``{`` 和 ``}`` —— 字符串里的花括号会让计数全错。
    也不能简单补 ``}``：如果截断点在一个字符串中间，
    得先把那个字符串收起来，否则补出来的还是非法 JSON。
    """
    stack: list[str] = []
    in_string: str | None = None
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_string:
                in_string = None
            continue
        if ch in ('"', "'"):
            in_string = ch
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack and stack[-1] == ch:
                stack.pop()
            # 多余的闭括号不处理 —— 让 json.loads 报错，别掩埋结构错误
    if not stack and not in_string:
        return text, False
    body = text
    if in_string:
        # 截断在字符串里：先收引号。末尾若是奇数个反斜杠要补一个，
        # 否则 \" 会把收尾引号吃掉。
        if body.endswith("\\") and (len(body) - len(body.rstrip("\\"))) % 2 == 1:
            body += "\\"
        body += in_string
    # 收完字符串后如果停在冒号上，这个键本来就没值 —— 补 null 才诚实。
    # 停在逗号上则相反：那个逗号后面的元素根本没写出来，
    # 必须**删掉逗号**再闭合，否则补出来是 `{"a": 1, null}` 还是非法 JSON。
    trimmed = body.rstrip()
    tail_ws = body[len(trimmed):]
    if trimmed.endswith(":"):
        body = trimmed + " null" + tail_ws
    elif trimmed.endswith(","):
        body = trimmed[:-1] + tail_ws
    return body + "".join(reversed(stack)), True


def repair_text(text: str) -> tuple[str, list[str]]:
    """把任意模型输出修成可解析的 JSON 文本。

    返回 ``(修好的文本, 做过的修复名列表)``。修复名是给日志和自检看的 ——
    「这次是靠哪一级救回来的」必须留痕，否则线上永远不知道模型退化成什么样了。
    """
    if not isinstance(text, str):
        raise JSONRepairError("输入不是字符串")
    repaired: list[str] = []

    work = _strip_invisible(text)
    if work != text:
        repaired.append("去不可见字符")

    work, did = _unwrap_fence(work)
    if did:
        repaired.append("剥代码围栏")

    work, did = _slice_object(work.strip())
    if did:
        repaired.append("截取 JSON 段")

    work, did = _drop_comments(work)
    if did:
        repaired.append("去注释")

    work, did = _normalize_quotes(work)
    if did:
        repaired.append("统一引号")

    work, did = _normalize_literals(work)
    if did:
        repaired.append("字面量归一")

    work, did = _quote_bare_keys(work)
    if did:
        repaired.append("补键名引号")

    work, did = _escape_raw_newlines(work)
    if did:
        repaired.append("转义裸换行")

    work, did = _drop_trailing_commas(work)
    if did:
        repaired.append("去尾逗号")

    work, did = _single_to_double(work)
    if did:
        repaired.append("单引号转双引号")

    work, did = _close_unbalanced(work)
    if did:
        repaired.append("补闭合括号")

    return work.strip(), repaired


def loads_lenient(text: str) -> tuple[Any, list[str]]:
    """解析成 Python 对象。返回 ``(对象, 修复记录)``。

    先试原样直解（保住「本来就没坏」这个事实，不虚报修复），
    再走逐级修复。全都不行才抛 :class:`JSONRepairError`。

    >> 只认对象和数组，不认裸标量 <<
    ``json.loads("42")`` 是合法的，但模型回一个「42」不可能是我们想要的
    结构化结果。放过去的结果是上层拿到一个 int，然后 ``.get(...)`` 抛
    AttributeError —— 报错位置离真因极远。宁可在这里说清楚。
    """
    if isinstance(text, (dict, list)):
        return text, ["已是对象"]
    if not isinstance(text, str) or not text.strip():
        raise JSONRepairError("内容为空")

    def _accept(value: Any) -> bool:
        return isinstance(value, (dict, list))

    raw = _strip_invisible(text).strip()
    for attempt in (raw, _unwrap_fence(raw)[0]):
        try:
            value = json.loads(attempt)
        except (json.JSONDecodeError, ValueError):
            continue
        if _accept(value):
            return value, []

    fixed, repaired = repair_text(raw)
    try:
        value = json.loads(fixed)
    except (json.JSONDecodeError, ValueError):
        value = None
    if value is not None and _accept(value):
        return value, repaired

    # 最后一级：把控制字符全压掉再试一次
    compact = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", fixed)
    try:
        value = json.loads(compact)
    except (json.JSONDecodeError, ValueError) as exc:
        raise JSONRepairError(
            "所有修复都试过仍不是合法 JSON（修复过："
            + ("、".join(repaired) or "无")
            + f"）：{exc}"
        ) from None
    if not _accept(value):
        raise JSONRepairError(
            f"解析结果是 {type(value).__name__}（{str(value)[:60]}），不是对象或数组"
        )
    return value, repaired + ["去控制字符"]


def extract_json_lenient(text: str) -> dict[str, Any]:
    """要一个 dict。拿到数组时取第一个元素（模型有时包一层 ``[{...}]``）。

    兼容旧 :func:`wda.ai.client.extract_json` 的调用约定：拿不到对象就抛
    ``ValueError``，不返回空 dict —— 空 dict 会被上层当成「字段都是默认值」，
    那是静默失效。
    """
    obj, _ = loads_lenient(text)
    if isinstance(obj, dict):
        return obj
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                return item
        raise JSONRepairError(f"JSON 是数组，里面没有对象：{str(obj)[:200]}")
    raise JSONRepairError(f"JSON 顶层不是对象（是 {type(obj).__name__}）")
