"""扫死变量：CSS 里 var(--x) 引用了但 :root 从未定义的 --x。

本项目最大故障模式是「静默失效」——变量没定义不会报错，只会让那条声明作废，
界面退回浏览器默认样式（灰底方按钮、黑色边框），看起来「奇怪」但测试全绿。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    ROOT / "wda" / "web" / "index.html",
    ROOT / "脚本" / "前端装配" / "新界面样式.css",
    ROOT / "脚本" / "前端装配" / "遗存组件.css",
]

DEF_RE = re.compile(r"(--[\w-]+)\s*:")
USE_RE = re.compile(r"var\(\s*(--[\w-]+)")


def strip_comments(t: str) -> str:
    t = re.sub(r"/\*.*?\*/", "", t, flags=re.S)
    return re.sub(r"<!--.*?-->", "", t, flags=re.S)


def defined(text: str) -> set[str]:
    """只看 :root / body 令牌区里的定义（--xb-* 令牌真身）。"""
    out: set[str] = set()
    for m in re.finditer(r":root[^{]*\{(.*?)\n\}", text, flags=re.S):
        out |= set(DEF_RE.findall(m.group(1)))
    return out


def main() -> int:
    html = strip_comments(FILES[0].read_text(encoding="utf-8"))
    known = defined(html)
    bad: dict[str, list[tuple[str, int]]] = {}
    for f in FILES:
        text = strip_comments(f.read_text(encoding="utf-8"))
        for i, line in enumerate(text.splitlines(), 1):
            for name in USE_RE.findall(line):
                if name.startswith("--xb-"):
                    continue
                if name in known:
                    continue
                bad.setdefault(name, []).append((f.name, i))
    total = sum(len(v) for v in bad.values())
    print(f"未定义的变量 {len(bad)} 个，引用 {total} 处")
    for name, hits in sorted(bad.items(), key=lambda kv: -len(kv[1])):
        files = sorted({h[0] for h in hits})
        print(f"  {name:<14} {len(hits):>3} 处  {','.join(files)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
