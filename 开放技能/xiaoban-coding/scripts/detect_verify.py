#!/usr/bin/env python
"""输出某个项目该跑哪些验证命令，以及哪些文件没有可用验证器。

为什么要有这个脚本
-----------------
「验证不许跳过」这条纪律，最容易破在**验证命令选错**上：
对 Go 项目跑 pytest、对没有本地 typescript 的项目跑 tsc、
对缺依赖的 Java 跑 javac —— 每一种都会产出一个**看起来像代码有问题**
的失败，而真因是命令选错了。

所以把选择逻辑做成**可执行的、可检查的**，而不是只写在提示词里。
提示词模型不一定照做，但这个脚本会给出确定答案。

用法
----
    python detect_verify.py <项目目录> [被修改的文件...]

不带文件时扫描整个项目，推断「改了什么类型的代码」。
输出是纯文本，管道友好。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

# ---------------------------------------------------------------- 语言表

DOC_OR_RESOURCE = {
    ".md", ".markdown", ".mdx", ".txt", ".rst", ".adoc", ".org",
    ".log", ".csv", ".tsv", ".yaml", ".yml", ".toml", ".ini",
    ".cfg", ".conf", ".xml", ".html", ".htm", ".css", ".scss",
    ".less", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".ico", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt",
    ".pptx", ".lock",
}
DOC_NAMES = {"readme", "license", "licence", "changelog", "notice"}

_JSON_CHECK = (
    "import json,pathlib,sys;"
    "json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8-sig'))"
)
_PS_CHECK = (
    "import sys,pathlib;"
    "p=pathlib.Path(sys.argv[1]);"
    "t=p.read_text(encoding='utf-8-sig',errors='replace');"
    "sys.exit(0 if '\\\\' not in t or t.count('{')==t.count('}') else 1)"
)

#: 后缀 -> (候选可执行文件, 命令模板)。**只收不依赖外部依赖的检查**。
LANG_CHECKS: dict[str, tuple[tuple[str, ...], str]] = {
    ".py":   ((), "python -m compileall -q {f}"),
    ".js":   (("node",), "node --check {f}"),
    ".mjs":  (("node",), "node --check {f}"),
    ".cjs":  (("node",), "node --check {f}"),
    ".json": ((), "python -c {jsoncode} {f}"),
    ".go":   (("gofmt",), "gofmt -l -e {f}"),
    ".c":    (("gcc",), "gcc -fsyntax-only {f}"),
    ".h":    (("gcc",), "gcc -fsyntax-only -x c {f}"),
    ".cc":   (("g++",), "g++ -fsyntax-only {f}"),
    ".cpp":  (("g++",), "g++ -fsyntax-only {f}"),
    ".cxx":  (("g++",), "g++ -fsyntax-only {f}"),
    ".hpp":  (("g++",), "g++ -fsyntax-only -x c++ {f}"),
    ".php":  (("php",), "php -l {f}"),
    ".rb":   (("ruby",), "ruby -c {f}"),
    ".sh":   (("bash",), "bash -n {f}"),
    ".bash": (("bash",), "bash -n {f}"),
    ".ps1":  ((), "python -c {pscode} {f}"),
}

#: 认得但**故意不给单文件检查器**的后缀，原因要如实报给用户。
NO_SINGLE_FILE_CHECK = {
    ".ts": "TypeScript 需要项目 tsconfig 与本地 typescript",
    ".tsx": "同 .ts，且需要 JSX 配置",
    ".jsx": "node --check 不认 JSX，需要 babel",
    ".java": "javac 缺 jar 包会报「找不到符号」，那是环境问题；"
             "有 pom.xml / build.gradle 时交给构建系统",
    ".kt": "kotlinc 未必在 PATH，且常需依赖",
    ".kts": "同 .kt",
    ".scala": "scalac 未必在 PATH，且常需依赖",
    ".cs": "需要 dotnet SDK 与项目文件",
    ".swift": "需要 swiftc（仅 macOS 自带）",
    ".dart": "需要 dart SDK",
    ".lua": "luac 未必在 PATH",
    ".rs": "rustc 单文件检查会因缺 crate 失败，交给 cargo",
}

#: (构建标记, 可执行候选, 命令, 覆盖的后缀)
BUILD_CHECKS = (
    (("go.mod",), ("go",), "go build ./...", frozenset({".go"})),
    (("Cargo.toml",), ("cargo",), "cargo check --quiet", frozenset({".rs"})),
    (("pom.xml",), ("mvn",), "mvn -q -o compile", frozenset({".java"})),
    (("build.gradle", "build.gradle.kts"), ("gradle",),
     "gradle -q compileJava", frozenset({".java", ".kt", ".kts"})),
)

SKIP_DIRS = {".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
             "__pycache__", ".mypy_cache", ".pytest_cache", "dist", "build",
             "target", ".idea", ".vscode", "vendor"}

#: 构建/依赖标记文件。它们**不参与验证** ——
#: 它们是「用什么命令验」的依据，本身不是待验代码。
#: 把 go.mod 列进「没有验证器」是纯噪音，会淹没真正重要的信息。
MANIFEST_NAMES = {
    "go.mod", "cargo.toml", "package.json", "package-lock.json",
    "pnpm-lock.yaml", "yarn.lock", "pyproject.toml", "requirements.txt",
    "pipfile", "setup.py", "setup.cfg", "tox.ini", "pytest.ini",
    "tsconfig.json", "pom.xml", "build.gradle", "build.gradle.kts",
    "makefile", "dockerfile", "justfile",
}


def have_tool(name: str, root: Path) -> bool:
    if shutil.which(name):
        return True
    if os.name == "nt":
        local = root / "node_modules" / ".bin" / (name + ".cmd")
    else:
        local = root / "node_modules" / ".bin" / name
    return local.exists()


def quote(arg: str) -> str:
    if not arg:
        return '""'
    if all(ch.isalnum() or ch in "._-/\\:" for ch in arg):
        return arg
    return '"' + arg.replace('"', '\\"') + '"'


def check_for(rel: str, root: Path) -> tuple[str | None, str | None]:
    """返回 (命令, 原因)，语义同 SKILL.md 承诺。"""
    suffix = Path(rel).suffix.lower()
    if suffix in DOC_OR_RESOURCE or Path(rel).stem.lower() in DOC_NAMES:
        return None, None
    if Path(rel).name.lower() in MANIFEST_NAMES:
        return None, None
    if suffix in NO_SINGLE_FILE_CHECK and suffix not in LANG_CHECKS:
        return None, NO_SINGLE_FILE_CHECK[suffix]

    spec = LANG_CHECKS.get(suffix)
    if spec is None:
        return None, "无可用检查器"
    for tool in spec[0]:
        if not have_tool(tool, root):
            return None, f"缺少验证工具 {tool}"

    arg = quote("./" + rel.replace("\\", "/"))
    if suffix == ".json":
        return f"python -c {quote(_JSON_CHECK)} {arg}", None
    if suffix == ".ps1":
        return f"python -c {quote(_PS_CHECK)} {arg}", None
    return spec[1].format(f=arg), None


def read_package_scripts(root: Path) -> dict:
    package = root / "package.json"
    if not package.is_file():
        return {}
    try:
        data = json.loads(package.read_text(encoding="utf-8-sig"))
    except (OSError, TypeError, ValueError):
        return {}
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return scripts if isinstance(scripts, dict) else {}


def scan(root: Path, limit: int = 4000) -> list[str]:
    out: list[str] = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in files:
            out.append(str((Path(base) / fn).relative_to(root)).replace("\\", "/"))
            if len(out) >= limit:
                return out
    return out


def detect(root: Path, touched: list[str]) -> tuple[list[str], list[str], set[str]]:
    """返回 (命令列表, 未覆盖说明列表, 已被覆盖的后缀)。"""
    cmds: list[str] = []
    uncovered: list[str] = []
    exts = {Path(t).suffix.lower() for t in touched}
    covered: set[str] = set()
    scripts = read_package_scripts(root)

    # 1. 项目级构建（真验证）
    for marks, tools, cmd, covers in BUILD_CHECKS:
        if not (exts & covers):
            continue
        if not any((root / m).is_file() for m in marks):
            continue
        if not any(have_tool(t, root) for t in tools):
            continue
        cmds.append(cmd)
        covered |= exts & covers

    # 2. Python 测试
    if ".py" in exts and ".py" not in covered:
        all_files = scan(root)
        has_tests = (root / "pytest.ini").is_file() or any(
            Path(f).name.startswith("test_") or Path(f).name.endswith("_test.py")
            for f in all_files)
        if has_tests:
            cmds.append("python -m pytest -q --no-header -x")
            covered.add(".py")

    # 3. TypeScript
    tsc = root / "node_modules" / "typescript" / "bin" / "tsc"
    if (root / "tsconfig.json").is_file() and tsc.is_file() and (exts & {".ts", ".tsx", ".jsx"}):
        cmds.append("node ./node_modules/typescript/bin/tsc --noEmit")
        covered |= exts & {".ts", ".tsx", ".jsx"}

    # 4. npm scripts
    web = {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"}
    name = next((n for n in ("typecheck", "check", "build", "test")
                 if isinstance(scripts.get(n), str) and scripts[n].strip()), None)
    if name and (exts & web) and not (covered & web):
        cmds.append("npm test --silent" if name == "test"
                    else f"npm run {name} --silent")
        covered |= exts & web

    # 5. lint 层
    if ".py" in exts and ".py" not in covered:
        pyproject = root / "pyproject.toml"
        has_cfg = False
        if pyproject.is_file():
            try:
                has_cfg = "[tool.ruff" in pyproject.read_text(encoding="utf-8", errors="replace")
            except OSError:
                has_cfg = False
        has_cfg = has_cfg or (root / "ruff.toml").is_file()
        if shutil.which("ruff"):
            cmds.append("python -m ruff check ." if has_cfg
                        else "python -m ruff check --select F .")
            covered.add(".py")
        elif shutil.which("flake8") and not has_cfg:
            cmds.append("python -m flake8 --select=F .")
            covered.add(".py")

    # 6. 兜底
    for rel in touched:
        if Path(rel).suffix.lower() in covered:
            continue
        cmd, reason = check_for(rel, root)
        if cmd:
            cmds.append(cmd)
        elif reason:
            uncovered.append(f"{rel}（{reason}）")
    return cmds, uncovered, covered


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    root = Path(argv[1]).resolve()
    if not root.is_dir():
        print(f"目录不存在：{root}")
        return 2

    touched = argv[2:] or scan(root)
    cmds, uncovered, _ = detect(root, touched)

    print(f"项目：{root.name}")
    print(f"待验证文件：{len(touched)} 个\n")

    if cmds:
        print("验证命令：")
        for c in cmds:
            print(f"  $ {c}")
    else:
        print("验证命令：无")

    if uncovered:
        print("\n没有可用验证器（这是环境限制，不是代码问题）：")
        for u in uncovered:
            print(f"  - {u}")
        print("\n不要因为这些文件「验证失败」就去改代码。")

    if not cmds:
        print("\n结论：没有可用的验证命令，无法证明改动正确。")
        print("如实报告「验证未完成」，不要宣布完成。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))