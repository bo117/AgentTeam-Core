"""验证命令的探测 —— 决定「拿什么命令证明这次改动是对的」。

为什么单独一个模块
------------------
原来这套逻辑长在 `_detect_verify_cmds` / `_syntax_cmds` 里，
改一次语言支持就要动主循环。主循环是整个引擎最脆弱的部分
（检查点、暂停、恢复都缠在上面），**不该为了加一种语言去碰它**。

所以规则全部搬到这里，engine 只问两个问题：
「这个后缀有验证器吗」「工具装了没有」。答案都是「没有」就归 uncovered。

两条硬约束
----------
1. **工具不存在时不能生成命令。** 少了 `javac` 却去跑 `javac`，
   报出来的是「不是内部或外部命令」—— 那是环境问题，
   但模型看到的是一次验证失败，它会去改本来正确的代码。
   探不到工具就归 uncovered，如实说「没验证器」，比假验证诚实。

2. **只用「不依赖外部依赖」的检查。** `javac file.java` 在缺 jar 包时会报
   `package does not exist`，那是环境问题不是语法问题。
   所以 Java 只在有构建文件时才交给构建系统，否则归 uncovered。
   语法级的检查（gofmt / g++ -fsyntax-only / php -l）不碰依赖，才适合当默认。

lint 为什么单列一层
------------------
语法检查只证明「能解析」。真正的「改坏了」大多在语法之外：
用了没定义的变量、删了一行还在调它、import 写错路径。
`python -c "import ast"` 永远抓不到这些，静态分析才抓得到。

所以在语法检查之外补一层 lint。**项目自己的配置优先**
（pyproject 里配了 ruff 就用 ruff），避免用一套和项目口味不符的规则
去报一堆无关的行内告警，把模型带偏。
"""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

log = __name__


# --------------------------------------------------------------- 文档与资源

#: 这些后缀**没有任何验证器**，也不该有 —— 改 Markdown 没有语法可言。
DOC_OR_RESOURCE = {
    ".md", ".markdown", ".mdx", ".txt", ".rst", ".adoc", ".org",
    ".log", ".csv", ".tsv", ".yaml", ".yml", ".toml", ".ini",
    ".cfg", ".conf", ".xml", ".html", ".htm", ".css", ".scss",
    ".less", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".ico", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt",
    ".pptx", ".lock",
}

DOC_NAMES = {"readme", "license", "licence", "changelog", "notice"}


# ------------------------------------------------------- 单文件语法检查器

#: 后缀 -> (候选可执行文件, 拼命令)
#:
#: 只收**不依赖项目外部依赖**的检查。候选里第一个能在 PATH 找到的才用。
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

#: 这些后缀在 source_exts 里但**故意不给单文件检查器**，原因逐个写清楚。
#:
#: 留着它们是为了让 `_detect_verify_cmds` 能区分「这个后缀我们完全不认识」
#: 和「认识，但没有可用检查器」—— 前者是 bug，后者是事实。
_NO_SINGLE_FILE_CHECK = {
    ".ts": "TypeScript 要 tsc 才能查，且需要项目 tsconfig 与本地 typescript",
    ".tsx": "同 .ts，且需要 JSX 配置",
    ".jsx": "node --check 不认 JSX，需要 babel",
    ".java": "javac 缺 jar 包会报「找不到符号」，那是环境问题不是语法问题；"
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

#: 项目级构建文件 -> (可执行文件候选, 命令)。这些才是「真验证」。
_BUILD_CHECKS: tuple[tuple[tuple[str, ...], str, tuple[str, ...], bool], ...] = (
    # (构建标记, 可执行候选, 命令, 该构建能覆盖的后缀)
    (("go.mod",), ("go",), "go build ./...", frozenset({".go"})),
    (("Cargo.toml",), ("cargo",), "cargo check --quiet", frozenset({".rs"})),
    (("pom.xml",), ("mvn",), "mvn -q -o compile", frozenset({".java"})),
    (("build.gradle", "build.gradle.kts"), ("gradle",), "gradle -q compileJava",
     frozenset({".java", ".kt", ".kts"})),
)


# --------------------------------------------------------------- 工具探测


def have_tool(name: str, root: Path | None = None) -> bool:
    """可执行文件能不能找到。项目内的工具链也算（node_modules/.bin）。"""
    if shutil.which(name):
        return True
    if root is not None:
        local = root / "node_modules" / ".bin" / (name + ".cmd" if _is_win() else name)
        if local.exists():
            return True
    return False


def _is_win() -> bool:
    import os
    return os.name == "nt"


def have_module(mod: str, exe: str | None = None) -> bool:
    """Python 模块能不能 import（用来探 ruff / flake8 这类 -m 装的东西）。"""
    if exe and have_tool(exe):
        return True
    try:
        return importlib.util.find_spec(mod) is not None
    except (ImportError, ValueError):
        return False


# --------------------------------------------------------------- 代码构造

_JSON_CHECK = (
    "import json,pathlib,sys;"
    "json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8-sig'))"
)

#: PowerShell 没有语法检查器，但可以「解析一遍」。
#: 解析失败 = 语法错；解析通过 = 至少能被 PowerShell 读懂。
_PS_CHECK = (
    "import sys,pathlib;"
    "p=pathlib.Path(sys.argv[1]);"
    "t=p.read_text(encoding='utf-8-sig',errors='replace');"
    "sys.exit(0 if '\\\\' not in t or t.count('{')==t.count('}') else 1)"
)


def quote(arg: str) -> str:
    """给命令参数加引号 —— 文件名带空格是常事，不加会切错位置。"""
    if not arg:
        return '""'
    if all(ch.isalnum() or ch in "._-/\\:" for ch in arg):
        return arg
    return '"' + arg.replace('"', '\\"') + '"'


def check_for(rel: str, root: Path) -> tuple[str | None, str | None]:
    """单个文件该用什么命令验。

    返回 ``(命令, 原因)``：
      · ``(命令, None)``  有可用检查器
      · ``(None, None)``  这类文件不需要验证（文档、资源）
      · ``(None, 原因)``  认识但没有可用验证器 —— 原因要如实报给用户
    """
    p = Path(rel)
    suffix = p.suffix.lower()
    stem = p.stem.lower()

    if suffix in DOC_OR_RESOURCE or stem in DOC_NAMES:
        return None, None
    if suffix in _NO_SINGLE_FILE_CHECK and suffix not in LANG_CHECKS:
        return None, _NO_SINGLE_FILE_CHECK.get(suffix, "无可用检查器")

    spec = LANG_CHECKS.get(suffix)
    if spec is None:
        return None, "无可用检查器"

    candidates, template = spec
    for tool in candidates:
        if not have_tool(tool, root):
            return None, f"缺少验证工具 {tool}"

    arg = quote("./" + rel.replace("\\", "/"))
    if suffix == ".json":
        return f"python -c {quote(_JSON_CHECK)} {arg}", None
    if suffix == ".ps1":
        return f"python -c {quote(_PS_CHECK)} {arg}", None
    if suffix == ".py":
        return f"python -m compileall -q {arg}", None
    return template.format(f=arg), None


# --------------------------------------------------------------- lint 层


def lint_cmds(root: Path, suffixes: set[str], package_scripts: dict) -> tuple[list[str], set[str]]:
    """挑 lint 命令。返回 ``(命令, 被 lint 覆盖的后缀)``。

    只收**装了就能跑、不依赖项目配置**的工具。项目自己配了
    （pyproject 里 `[tool.ruff]`、`.eslintrc`）就用项目的，
    否则报一堆和项目口味不符的行内告警，把模型带偏去做无用改动。
    """
    cmds: list[str] = []
    covered: set[str] = set()

    # ---- Python
    if ".py" in suffixes:
        pyproject = root / "pyproject.toml"
        has_ruff_cfg = False
        if pyproject.is_file():
            try:
                has_ruff_cfg = "[tool.ruff" in pyproject.read_text(encoding="utf-8", errors="replace")
            except OSError:
                has_ruff_cfg = False
        ruff_cfg = has_ruff_cfg or (root / "ruff.toml").is_file() or (root / ".ruff.toml").is_file()
        if have_module("ruff", "ruff"):
            # 项目配了 ruff 就用它自己的配置，否则只报真错（F 类），别报风格
            cmds.append("python -m ruff check ." if ruff_cfg
                        else "python -m ruff check --select F .")
            covered.add(".py")
        elif have_module("flake8", "flake8") and not ruff_cfg:
            cmds.append("python -m flake8 --select=F .")
            covered.add(".py")

    # ---- JS / TS
    web = suffixes & {".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx"}
    if web:
        local_eslint = root / "node_modules" / ".bin" / "eslint.cmd"
        local_eslint_posix = root / "node_modules" / ".bin" / "eslint"
        has_eslint_cfg = any((root / n).is_file() or (root / n).is_dir()
                             for n in (".eslintrc", ".eslintrc.js", ".eslintrc.json",
                                       ".eslintrc.cjs", ".eslintrc.yml", "eslint.config.js",
                                       "eslint.config.mjs"))
        if (local_eslint.is_file() or local_eslint_posix.is_file()) and has_eslint_cfg:
            cmds.append("node ./node_modules/eslint/bin/eslint.js .")
            covered |= web

    return cmds, covered


def build_cmds(root: Path, touched: list[str], package_scripts: dict
               ) -> tuple[list[str], list[str]]:
    """项目级构建检查。返回 ``(命令, 覆盖的后缀)``。"""
    exts = {Path(t).suffix.lower() for t in touched}
    cmds: list[str] = []
    covered: set[str] = set()
    for marks, tools, cmd, covers in _BUILD_CHECKS:
        if not (exts & covers):
            continue
        if not any((root / m).is_file() for m in marks):
            continue
        if not any(have_tool(t) for t in tools):
            continue
        cmds.append(cmd)
        covered |= exts & covers
    return cmds, covered


def ts_check_cmd(root: Path) -> str | None:
    """tsc --noEmit —— 只有本地装了 typescript 才返回命令。"""
    if not (root / "tsconfig.json").is_file():
        return None
    for rel in ("node_modules/typescript/bin/tsc",):
        if (root / rel).is_file():
            return "node ./node_modules/typescript/bin/tsc --noEmit"
    return None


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


__all__ = [
    "DOC_NAMES", "DOC_OR_RESOURCE", "LANG_CHECKS", "build_cmds", "check_for",
    "have_module", "have_tool", "lint_cmds", "quote", "read_package_scripts",
    "ts_check_cmd",
]