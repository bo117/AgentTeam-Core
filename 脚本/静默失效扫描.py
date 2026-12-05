"""静默失效类 bug 全项目扫描器

找的是同一类病：不报错、只是不工作。
分五类：
  1 空吞 catch       —— 失败被吞掉，界面停在旧状态
  2 typeof 兜底      —— 调了可能不存在的函数，掉了就静默跳过
  3 占位文案         —— 用户看到的是"还没做"而不是"坏了"
  4 静默 return      —— 中途 return 掉了，外层以为成功了
  5 兜底默认值       —— 失败时给个假值，用户分不清真假
"""
import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = ROOT / "wda" / "web" / "index.html"
SRC_RAW = HTML.read_text(encoding="utf-8")


def strip_comments(src):
    """把 JS 注释替换成等长空格。

    必须**保持行数和列数完全不变** —— 否则行号全错位，
    报出来的位置会指向别的代码。这是第二次栽在这类坐标系问题上。

    >> 踩坑：字符串识别器不能靠「单双引号」判断 <<
    第一版把 `'` 当字符串开始，于是中文注释里的「获取二维码」
    被当成未闭合字符串，后面整段全部错位 —— 表现为
    「明明写了剥离，注释却还是被扫出来」。
    教训：中文代码里引号满天飞（顿号、引号、书名号），
    靠字符类别判断状态是不可靠的。改成**只认真正的 JS 语法位置**：
    引号必须紧跟 = ( , : [ ! & | ? { } ; 之后（或是行首/空白后），
    否则它就是标点，不是字符串。HTML 属性里的引号同理靠这个规则排除。
    """
    out = []
    i, n = 0, len(src)
    # 上一个有效字符（用来判断引号是不是字符串的开头）
    prev = "\n"

    def is_string_start():
        if prev in "=(,:[!&|?{;}":
            return True
        return prev == "\n" or prev.isspace()

    while i < n:
        c = src[i]
        if (c == '"' or c == "'" or c == "`") and is_string_start():
            q = c
            out.append(c)
            i += 1
            while i < n:
                if src[i] == "\\":
                    out.append(src[i:i + 2])
                    if src[i + 1] == "\n":
                        prev = "\n"
                    i += 2
                    continue
                if src[i] == q:
                    out.append(src[i])
                    i += 1
                    break
                if src[i] == "\n" and q != "`":
                    # 普通引号不跨行 —— 没闭合说明我误判了。
                    # 这里输出**一次**换行就够了：
                    # 之前是先 append(src[i]) 又 append("\n")，
                    # 同一个换行被写了两遍 → 行数凭空 +3。
                    # >> 坑：改行数敏感代码时，先把分支列全再动手 <<
                    # 只修了「字符串未闭合」，没发现「已输出再补一次」这半边。
                    out.append("\n")
                    prev = "\n"
                    i += 1
                    break
                out.append(src[i])
                i += 1
            prev = q
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            while i < n and not (src[i] == "*" and i + 1 < n and src[i + 1] == "/"):
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            for _ in range(2):
                if i < n:
                    out.append(" ")
                    i += 1
            prev = " "
            continue
        out.append(c)
        if not c.isspace():
            prev = c
        i += 1
    res = "".join(out)
    # 两道断言。行数对但字符数错，同样会让位置偏移。
    # >> 坑：口径必须一致 <<
    # 断言用 count("\n")，但下面扫描用 splitlines()。
    # 末行没有换行时，前者比后者少 1 —— 于是「明明行数对」也会报错。
    # 教训：**校验和消费必须用同一个函数**，否则对不上。
    assert len(res.splitlines()) == len(src.splitlines()), (
        f"剥注释改变了行数（{len(src.splitlines())} → {len(res.splitlines())}），行号会全错")
    assert len(res) == len(src), (
        f"剥注释改变了长度（{len(src)} → {len(res)}），列号会全错")
    return res


SRC = strip_comments(SRC_RAW)

findings = []


def add(kind, where, line, text, why):
    findings.append({
        "kind": kind, "where": where, "line": line,
        "text": text.strip()[:110], "why": why,
    })


# ---------------------------------------------------------------- 1 空吞 catch
# >> 踩坑：扫描器会把自己写的注释当成 bug <<
# 注释里写「原来是 catch {}」也会被正则命中。
# 上面 strip_comments 已剥掉注释，位置才能对得上。
for i, ln in enumerate(SRC.splitlines(), 1):
    m = re.search(r"catch\s*(?:\((?P<p>\w*)\))?\s*\{(?P<b>[^}]*)\}", ln)
    if not m:
        continue
    body = m.group("b").strip()
    # 剥掉行注释再判空
    bare = re.sub(r"//.*$", "", body).strip()
    if bare == "":
        add("空吞catch", "index.html", i, ln,
            "失败被完全吞掉，界面停在旧状态，日志里什么都没有")
    elif re.match(r"^return\s*;?$", bare):
        add("静默return", "index.html", i, ln,
            "中途 return，外层以为成功了")

# ------------------------------------------------------- 2 typeof 兜底调用
for i, ln in enumerate(SRC.splitlines(), 1):
    if re.search(r"typeof\s+\w+\s*===?\s*['\"]function['\"]", ln):
        add("typeof兜底", "index.html", i, ln,
            "函数不存在时静默跳过，正是设置页变占位的那一行")

# ---------------------------------------------------------- 3 占位文案
PLACEHOLDER = ["还在配置中", "开发中", "敬请期待", "暂不支持", "待实现",
               "即将上线", "尚未", "TODO", "coming soon"]
for i, ln in enumerate(SRC.splitlines(), 1):
    for w in PLACEHOLDER:
        if w in ln:
            # 注释行不算
            st = ln.strip()
            if st.startswith("//") or st.startswith("*"):
                continue
            add("占位文案", "index.html", i, ln,
                "用户看到的是'还没做'，不是'坏了'——把 bug 伪装成了功能")
            break

# ------------------------------------------------- 4 fetch 无错误处理
# 教训：窗口要够大，且必须确认 fetch 所在行本身在 try 块里。
# 之前用 ±6/±14 的固定窗口，虚报了 4 处（实际都在 catch 里）。
# 改成向上找最近的 `try {`，向下找对应的 catch。
lines = SRC.splitlines()


def _try_open_before(idx):
    """这一行是否处在一个还没闭合的 try 块里（粗判：向上找 try）。"""
    for j in range(idx, max(-1, idx - 30), -1):
        if re.search(r"\btry\s*\{", lines[j]):
            return True
        # 出了函数就说明不在 try 里了
        if re.match(r"^\s{0,4}(function|\}\s*$)", lines[j]):
            return False
    return False


for i, ln in enumerate(lines, 1):
    if "fetch(" not in ln:
        continue
    if _try_open_before(i - 1):
        continue
    window = "\n".join(lines[max(0, i - 3): i + 25])
    if "catch" in window:
        continue
    add("fetch无兜底", "index.html", i, ln,
        "这个请求失败时没有任何提示")

# ------------------------------------------------------- 5 后端 except pass
for py in sorted((ROOT / "wda").rglob("*.py")):
    if "__pycache__" in str(py):
        continue
    try:
        src = py.read_text(encoding="utf-8")
        tree = ast.parse(src)
    except Exception:
        continue
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        body = node.body
        # 只吞不报：body 全是 pass / continue / ellipsis
        if len(body) <= 2 and all(
            isinstance(b, (ast.Pass, ast.Continue, ast.Expr))
            and not (isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant)
                     and b.value.value is Ellipsis)
            for b in body
        ):
            # 区分「正常保护」和「真静默」：
            # 带日志的、带 continue 的（重试循环）、已知异常类型（WSDisconnect 等）
            # 都算有意为之，不该报。只有「无日志 + 宽泛 Exception + 纯 pass」才可疑。
            seg = ast.get_source_segment(src, node) or ""
            has_log = re.search(r"\blog\b|logger\.|logging\.", seg)
            has_cont = any(isinstance(b, ast.Continue) for b in body)
            exc = ast.unparse(node.type) if node.type else ""
            known = exc not in ("", "Exception", "BaseException")
            if has_log or has_cont or known:
                continue
            add("except吞", str(py.relative_to(ROOT)).replace("\\", "/"),
                node.lineno, f"except {exc}",
                "宽泛异常被纯 pass 吞掉 —— 没有日志，调用方以为成功了")

# ------------------------------------------------------------------ 6 配置名错位
# 前端发的配置 key vs 后端认的 key
KEYWORDS = {
    "确认类": ["confirm", "confirm_actions"],
}
cfg_py = (ROOT / "wda" / "config.py")
if cfg_py.exists():
    cfg_src = cfg_py.read_text(encoding="utf-8")
    for group, kws in KEYWORDS.items():
        for k in kws:
            if k in SRC and k not in cfg_src:
                add("配置名错位", "index.html", 0, f"{group}:{k}",
                    "前端发了这个 key，后端配置里找不到 —— 该项等于摆设")

# ------------------------------------------------------------------ 白名单
# 已确认无害的写法。留着它们是为了**让真 bug 显形**——
# 扫描器一旦满屏误报，就没人看它的输出了，那才是真浪费。
# 每条都要写清「为什么无害」，否则过三个月没人敢删。
# >> 按内容特征匹配，不按行号 <<
# 行号一改就全失效，而且会给人「改完行号对不上就当没 bug」的错觉。
WHITELIST = [
    # 右键菜单项：点完菜单必然关闭，回调失败不该再弹错
    ("m.classList.remove('open')", "ctxMenu 关闭回调，回调失败不影响菜单已关闭"),
    # localStorage 写入：隐私模式下必然失败，那是浏览器的既定行为
    ("localStorage.setItem(FS_KEY", "localStorage 写入，隐私模式失败是既定行为"),
    # WebSocket 可能收到非 JSON 控制帧（心跳），跳过是正确行为
    ("JSON.parse(ev.data)", "WebSocket 控制帧不是 JSON，跳过是对的"),
    # Proxy 转发：typeof 判断是标准写法，不是「怕函数不存在」的兜底
    ("v.bind(target)", "Proxy get 的标准 bind 写法，不是兜底"),
]

findings = [f for f in findings if not any(p in f["text"] for p, _ in WHITELIST)]

KINDS = {}
for f in findings:
    KINDS.setdefault(f["kind"], []).append(f)

print("=" * 74)
print("静默失效类 bug 扫描结果")
print("=" * 74)
total = 0
for k in ["空吞catch", "静默return", "typeof兜底", "占位文案",
          "fetch无兜底", "except吞", "配置名错位"]:
    items = KINDS.get(k, [])
    if not items:
        continue
    total += len(items)
    print(f"\n【{k}】{len(items)} 处")
    print("-" * 74)
    for f in items:
        print(f"  {f['where']}:{f['line']}")
        print(f"    {f['text']}")
        print(f"    → {f['why']}")

print("\n" + "=" * 74)
print(f"合计 {total} 处")
print("=" * 74)

out = ROOT / "脚本" / "outputs" / "静默失效扫描.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(findings, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"明细已写入 {out}")