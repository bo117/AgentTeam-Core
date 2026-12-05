"""代码库扫描 —— 让模型先「看见」再动手。

为什么单独做这一层
----------------
代码任务的成败几乎全在「它有没有看到该看的文件」：

  · 把它丢进一个陌生项目让它自己 ls —— 它会瞎猜，改错地方
  · 把整个仓库塞进上下文 —— 它会被淹没，还烧掉几万 token

所以这里做两件事：
  1. **repo map**   一棵带规模信息的文件树，几百 token 说清项目长什么样
  2. **按需取文件** 模型要哪个给哪个，带行号、带大小闸门

「看见」这件事本身就是算力的一部分 —— 看不到就一定会猜。
"""

from __future__ import annotations

import ast
import bisect
import fnmatch
import os
import re
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..logging_setup import get_logger

log = get_logger("coding.workspace")

#: 永远不看的目录。不是「不重要」，是「看了有害」：
#: 里面全是噪声和机器生成的东西，会挤掉真正该看的文件。
SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "__pycache__",
    "node_modules", ".next", ".nuxt", "dist", "build", "target",
    ".idea", ".vscode", ".vs", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".tox", "coverage", "htmlcov", ".gradle",
    ".workbuddy", ".DS_Store", "$RECYCLE.BIN", "System Volume Information",
}

#: 扩展名 -> 语言。用于统计和给模型提示「这是个什么项目」。
LANG_BY_EXT = {
    ".py": "Python", ".pyi": "Python",
    ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".jsx": "JavaScript",
    ".java": "Java", ".kt": "Kotlin", ".scala": "Scala",
    ".go": "Go", ".rs": "Rust", ".rb": "Ruby", ".php": "PHP",
    ".c": "C", ".h": "C", ".cc": "C++", ".cpp": "C++", ".hpp": "C++",
    ".cs": "C#", ".swift": "Swift", ".m": "Objective-C",
    ".sh": "Shell", ".bash": "Shell", ".ps1": "PowerShell", ".bat": "Batch",
    ".sql": "SQL", ".vue": "Vue", ".svelte": "Svelte",
    ".html": "HTML", ".htm": "HTML", ".css": "CSS", ".scss": "SCSS", ".less": "Less",
    ".json": "JSON", ".yaml": "YAML", ".yml": "YAML", ".toml": "TOML",
    ".ini": "INI", ".cfg": "INI", ".xml": "XML", ".md": "Markdown",
    ".txt": "Text", ".csv": "CSV", ".lua": "Lua", ".dart": "Dart",
}

#: 明确是二进制/不该读进来的
BINARY_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".svg",
    ".pdf", ".zip", ".tar", ".gz", ".7z", ".rar", ".xz",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".class", ".jar",
    ".mp3", ".mp4", ".avi", ".mov", ".wav", ".flac",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".xlsx", ".xlsm", ".docx", ".pptx", ".db", ".sqlite", ".pyc",
}

#: 单个文件最多读多少字节。超了就只给头尾，并明确告诉模型「被截断了」
MAX_FILE_BYTES = 400_000
#: repo map 最多列多少行。超过就按目录聚合，不然它自己就把上下文吃光
MAX_MAP_LINES = 600

#: 扫描缓存 TTL（秒）。/api/state 每 5 秒轮询一次都会走到 scan()，
#: 没有它就是每 5 秒全量重扫一遍文件树 —— 真实日志里一天刷了几万条。
SCAN_TTL = 30.0

#: 路径 -> Workspace 单例（见 Workspace.shared）
_SHARED: dict[str, "Workspace"] = {}


@dataclass
class FileInfo:
    path: Path
    rel: str
    size: int
    lang: str = ""
    lines: int = 0

    def to_dict(self) -> dict:
        return {"rel": self.rel, "size": self.size,
                "lang": self.lang, "lines": self.lines}


@dataclass
class RepoMap:
    root: Path
    files: list[FileInfo] = field(default_factory=list)
    langs: dict[str, int] = field(default_factory=dict)
    total_lines: int = 0
    truncated: bool = False

    def summary(self) -> str:
        if not self.langs:
            return "空目录"
        top = sorted(self.langs.items(), key=lambda kv: -kv[1])[:4]
        return " · ".join(f"{k} {v}" for k, v in top)


class Workspace:
    """一个可读可写的代码目录。

    通常指向当前空间；也可以指任意目录（用户说「改某个项目」时）。
    """

    def __init__(self, root: Path, *, max_files: int = 4000) -> None:
        root = Path(os.path.abspath(root))
        for part in (root, *root.parents):
            if self.is_reparse(part):
                raise ValueError(f"拒绝重解析工作区：{part}")
        self.root = root.resolve()
        self.max_files = max_files
        self._map: RepoMap | None = None
        self._map_ts: float = 0.0

    # ---------------------------------------------------------- 安全检查

    def resolve(self, rel: str) -> Path:
        """把相对路径解析成绝对路径，**并确保它没跑出工作区**。

        这道检查必须有：模型给出的路径是不可信的，`../../` 很常见
        （有时是幻觉，有时是被仓库里的内容带偏）。

        >> 踩过的坑 <<
        第一版写的是 ``rel.lstrip("./")``。**`lstrip` 是「剥掉字符集」不是
        「去掉前缀」** —— 它会把 `"../../etc/passwd"` 前面所有的 `.` 和 `/`
        一起剥掉，变成 `"etc/passwd"`，也就是工作区内的一个路径。
        结果越界访问被**悄悄改写**成读另一个文件：
          · 不报错，看起来正常
          · 自测里「拦住 ../../etc/passwd」直接失败
        修法：只去字面的 `./` 前缀，然后**显式拒绝** `..` 分段和绝对路径。
        """
        rel = (rel or "").strip().strip('"').strip("'").replace("\\", "/")

        # 只剥字面的 "./" 前缀，一次两个字符
        while rel.startswith("./"):
            rel = rel[2:]

        if not rel or rel == ".":
            return self.root

        # 绝对路径直接拒 —— 不猜用户想指哪儿
        if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
            raise ValueError(f"不接受绝对路径：{rel}（请用工作区内的相对路径）")

        if ".." in rel.split("/"):
            raise ValueError(f"路径里有 .. ，不接受：{rel}")

        parts = rel.split("/")
        if any(":" in part or part.endswith((" ", ".")) for part in parts if part):
            raise ValueError(f"拒绝特殊路径：{rel}")
        p = self.root
        if self.is_reparse(p):
            raise ValueError("工作区已被替换为重解析目录")
        for part in parts:
            p = p / part
            if self.is_reparse(p):
                raise ValueError(f"拒绝符号链接/重解析路径：{rel}")
        try:
            p.resolve().relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"路径跑出工作区了：{rel}") from exc
        return p

    @staticmethod
    def is_reparse(path: Path) -> bool:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        return (stat.S_ISLNK(info.st_mode)
                or bool(getattr(info, "st_file_attributes", 0) & 0x400))

    def rel_of(self, p: Path) -> str:
        try:
            return str(p.resolve().relative_to(self.root)).replace("\\", "/")
        except ValueError:
            return str(p)

    # ---------------------------------------------------------- 扫描

    def scan(self, *, force: bool = False, ignore: list[str] | None = None) -> RepoMap:
        """扫一遍文件树。结果缓存，除非 force。

        >> 缓存带 TTL，这行注释是用 5 秒一次的真实日志换来的 <<
        2026-10-16 用户反馈「很慢」。查日志发现 `coding.workspace 扫描…601 个文件`
        **每 5 秒一条** —— 前端 /api/state 轮询 → system_parts() →
        每次新建 Workspace 对象，实例级缓存形同虚设。
        除了下面的模块级单例，这里再加 TTL：invalidate/force 之外的
        重扫最快也要间隔 SCAN_TTL 秒（文件树 30 秒内不会大变，
        但每 5 秒白扫 601 个文件是真的在烧 CPU 和磁盘）。
        """
        now = time.time()
        if (self._map is not None and not force
                and now - self._map_ts < SCAN_TTL):
            return self._map

        m = RepoMap(root=self.root)
        ignore = ignore or []
        n = 0
        for dirpath, dirnames, filenames in os.walk(self.root):
            # 就地改 dirnames 才能真的剪掉子树 —— 事后过滤是没用的
            dirnames[:] = [
                d for d in dirnames
                if d not in SKIP_DIRS and not d.startswith(".")
                and not self.is_reparse(Path(dirpath) / d)
                and not any(fnmatch.fnmatch(d, p) for p in ignore)
            ]
            for name in filenames:
                if name.startswith(".") and name not in (".gitignore", ".env.example"):
                    continue
                if any(fnmatch.fnmatch(name, p) for p in ignore):
                    continue
                p = Path(dirpath) / name
                if self.is_reparse(p):
                    continue
                ext = p.suffix.lower()
                if ext in BINARY_EXT:
                    continue
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                lang = LANG_BY_EXT.get(ext, "")
                if not lang and ext:
                    continue          # 不认识的扩展名，多半不是源码
                info = FileInfo(path=p, rel=self.rel_of(p), size=size, lang=lang)
                m.files.append(info)
                if lang:
                    m.langs[lang] = m.langs.get(lang, 0) + 1
                n += 1
                if n >= self.max_files:
                    m.truncated = True
                    break
            if n >= self.max_files:
                break

        m.files.sort(key=lambda f: f.rel)
        self._map = m
        self._map_ts = time.time()
        log.info("扫描 %s：%d 个文件，%s", self.root, len(m.files), m.summary())
        return m

    def invalidate(self) -> None:
        self._map = None

    # ---------------------------------------------------------- 共享单例

    @classmethod
    def shared(cls, root: Path | str) -> "Workspace":
        """同一路径返回同一个实例（模块级缓存）。

        为什么需要：/api/state 每 5 秒轮询一次、preamble 每轮对话都
        要项目结构 —— 各自 ``Workspace(root)`` 就是各自从头扫一遍文件树
        （真实日志：一天刷几万条「扫描 601 个文件」）。共享之后，
        TTL 缓存才真正生效；写工具 invalidate 的是同一个实例，
        改完文件下一个读方立刻看到新树。
        """
        key = str(Path(os.path.abspath(root))).lower()
        ws = _SHARED.get(key)
        if ws is None:
            ws = cls(Path(root))
            _SHARED[key] = ws
        return ws

    # ---------------------------------------------------------- repo map

    def repo_map(self, *, max_lines: int = MAX_MAP_LINES,
                 focus: str = "") -> str:
        """给模型看的项目全貌。

        形态是有意的：**目录树 + 每个文件的规模**，不是文件内容。
        - 树让模型知道结构
        - 规模让它知道哪个文件值得看（几百行的核心 vs 三行的 __init__）

        超过预算就按目录聚合 —— 宁可粗一点，也不能把上下文吃光。
        """
        m = self.scan()
        if not m.files:
            return f"{self.root}\n（没有可读的源码文件）"

        head = [
            f"工作区 {self.root}",
            f"共 {len(m.files)} 个文件，{m.summary()}",
            "",
        ]

        # 按顶层目录分组，先看有多大
        groups: dict[str, list[FileInfo]] = {}
        for f in m.files:
            parts = f.rel.split("/")
            key = "/".join(parts[:2]) if len(parts) > 2 else parts[0]
            groups.setdefault(key, []).append(f)
        if focus:
            # 有焦点目录就把它排前面
            groups = dict(sorted(groups.items(),
                                 key=lambda kv: (focus not in kv[0], -len(kv[1]))))

        lines = list(head)
        budget = max_lines - len(head)
        for key, items in groups.items():
            if budget <= 0:
                lines.append("  …（还有更多，用 list_files 看）")
                m.truncated = True
                break
            if len(items) == 1:
                f = items[0]
                lines.append(f"  {f.rel}  ({f.lang}, {_human(f.size)})")
                budget -= 1
                continue
            lines.append(f"  {key}/  （{len(items)} 个文件）")
            budget -= 1
            shown = items[:max(0, budget - 1)]
            for f in shown:
                sub = f.rel[len(key):].lstrip("/")
                lines.append(f"    {sub}  ({f.lang}, {_human(f.size)})")
            budget -= len(shown)
            if len(items) > len(shown):
                lines.append(f"    …还有 {len(items) - len(shown)} 个")
                budget -= 1

        return "\n".join(lines)

    # ---------------------------------------------------------- 读

    def read(self, rel: str, *, start: int = 0, end: int = 0,
             numbered: bool = True) -> tuple[str, str]:
        """读文件。返回 (带行号的文本, 错误说明)。

        ``start``/``end`` 是 1 基的行号，``end=0`` 表示到文件末尾。
        大文件只读前 ``MAX_FILE_BYTES``，但编辑用的 ``read_raw`` 会直接拒绝，
        避免把截断内容写回去而破坏文件尾部。
        """
        try:
            p = self.resolve(rel)
        except ValueError as exc:
            return "", str(exc)

        if not p.exists():
            return "", f"文件不存在：{rel}"
        if self.is_reparse(p):
            return "", f"拒绝读取重解析路径：{rel}"
        if p.is_dir():
            return "", f"{rel} 是个目录，不是文件"

        ext = p.suffix.lower()
        if ext in BINARY_EXT:
            return "", f"{rel} 是二进制文件，读不了"

        try:
            size = p.stat().st_size
            with p.open("rb") as fh:
                raw = fh.read(MAX_FILE_BYTES + 1)
        except OSError as exc:
            return "", f"读不了 {rel}：{exc}"

        truncated = size > MAX_FILE_BYTES
        text = _decode(raw[:MAX_FILE_BYTES])
        all_lines = text.splitlines()
        total = len(all_lines)

        s = max(1, start or 1)
        e = min(total, end) if end else total
        chunk = all_lines[s - 1:e]

        if numbered:
            width = len(str(e))
            body = "\n".join(f"{s + i:>{width}}  {ln}" for i, ln in enumerate(chunk))
        else:
            body = "\n".join(chunk)

        note = ""
        if truncated:
            note = f"\n（文件 {_human(size)}，只读了前 {_human(MAX_FILE_BYTES)}）"
        elif s > 1 or e < total:
            note = f"\n（全文共 {total} 行，这里显示 {s}-{e}）"

        return body + note, ""

    def read_raw(self, rel: str) -> tuple[str, str]:
        """读取完整原文；超过限额直接拒绝，绝不返回可被写回的截断内容。"""
        try:
            p = self.resolve(rel)
        except ValueError as exc:
            return "", str(exc)
        if not p.exists():
            return "", f"文件不存在：{rel}"
        if self.is_reparse(p):
            return "", f"拒绝读取重解析路径：{rel}"
        if p.is_dir():
            return "", f"{rel} 是个目录，不是文件"
        if p.suffix.lower() in BINARY_EXT:
            return "", f"{rel} 是二进制文件，读不了"
        try:
            size = p.stat().st_size
            if size > MAX_FILE_BYTES:
                return "", (f"拒绝编辑 {rel}：文件 {_human(size)} 超过完整读取上限 "
                             f"{_human(MAX_FILE_BYTES)}，原文件未修改")
            with p.open("rb") as fh:
                raw = fh.read(MAX_FILE_BYTES + 1)
            if len(raw) > MAX_FILE_BYTES:
                return "", f"拒绝编辑 {rel}：读取时文件超过完整读取上限，原文件未修改"
            if b"\x00" in raw:
                return "", f"拒绝编辑 {rel}：不是 UTF-8 文本，原文件未修改"
            try:
                return raw.decode("utf-8"), ""
            except UnicodeDecodeError:
                return "", f"拒绝编辑 {rel}：不是 UTF-8 文本，原文件未修改"
        except OSError as exc:
            return "", f"读不了 {rel}：{exc}（原文件未修改）"

    def write_atomic(self, rel: str, text: str, *, expected: str | None) -> None:
        """临时文件写完再替换，读取、编码、写入失败时保留原文件。"""
        import tempfile
        p = self.resolve(rel)
        if p.exists() and self.is_reparse(p):
            raise ValueError(f"拒绝写入重解析路径：{rel}")
        raw = text.encode("utf-8")
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError("拒绝写入：内容超过完整读取上限，原文件未修改")
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as fh:
                tmp = Path(fh.name)
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            if expected is None:
                # 原子创建，不覆盖检查之后新出现的文件。
                os.link(tmp, p)
            else:
                current, err = self.read_raw(rel)
                if err or current != expected:
                    raise ValueError(err or "文件已被其他操作修改，拒绝覆盖")
                os.chmod(tmp, p.stat().st_mode)
                os.replace(tmp, p)
        finally:
            if tmp is not None and tmp.exists():
                tmp.unlink()

    # ---------------------------------------------------------- 找

    def symbols(self, rel: str = "", *, glob: str = "", query: str = "",
                max_hits: int = 60) -> tuple[str, str]:
        """只读符号定位；Python 用 AST，JS/TS 用启发式正则，不加载源码。"""
        if not all(isinstance(value, str) for value in (rel, glob, query)):
            return "", "symbols 的 path、glob、query 必须是字符串"
        if type(max_hits) is not int or not 1 <= max_hits <= 200:
            return "", "symbols 的 max_hits 必须是 1-200 的整数"
        supported = {".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}
        try:
            base = self.resolve(rel)
            if not base.exists():
                return "", f"路径不存在：{rel or '.'}"
            if base.is_file():
                if base.suffix.lower() not in supported:
                    return "", f"symbols 不支持该文件类型：{rel}（仅 Python/JS/TS）"
                files = [self.rel_of(base)]
                scan_limited = False
            elif base.is_dir():
                files = []
                scan_limited = False
                walk_errors = []
                for directory, dirs, names in os.walk(base, followlinks=False,
                                                       onerror=walk_errors.append):
                    self.resolve(self.rel_of(Path(directory)))
                    dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS
                                     and not d.startswith(".")
                                     and not self.is_reparse(Path(directory) / d))
                    for name in sorted(names):
                        p = Path(directory) / name
                        if p.suffix.lower() not in supported or self.is_reparse(p):
                            continue
                        files.append(self.rel_of(p))
                        if len(files) >= self.max_files:
                            scan_limited = True
                            break
                    if scan_limited:
                        break
                if walk_errors:
                    return "", f"symbols 扫描失败：{walk_errors[0]}"
            else:
                return "", f"不是普通文件或目录：{rel}"
        except (ValueError, OSError) as exc:
            return "", f"symbols 路径错误：{exc}"

        hits: list[str] = []
        errors: list[str] = []
        limited = False
        for name in sorted(files):
            pattern = glob.replace("\\", "/")
            if pattern and not (fnmatch.fnmatch(name, pattern)
                                or fnmatch.fnmatch(Path(name).name, pattern)
                                or (pattern.startswith("**/")
                                    and fnmatch.fnmatch(name, pattern[3:]))):
                continue
            try:
                # 每次读取都重新校验路径，不能信任扫描结果或缓存。
                p = self.resolve(name)
                if not stat.S_ISREG(p.stat().st_mode):
                    raise ValueError("不是普通文件")
                if p.stat().st_size > MAX_FILE_BYTES:
                    raise ValueError(f"超过完整读取上限 {_human(MAX_FILE_BYTES)}")
                with p.open("rb") as fh:
                    raw = fh.read(MAX_FILE_BYTES + 1)
                if len(raw) > MAX_FILE_BYTES:
                    raise ValueError("读取时文件超过完整读取上限")
                if b"\x00" in raw:
                    raise ValueError("不是文本文件（包含 NUL）")
                text = raw.decode("utf-8-sig")
                found = (_python_symbols(text) if p.suffix.lower() in {".py", ".pyi"}
                         else _js_symbols(text))
                for line, kind, symbol, signature in found:
                    if query.casefold() not in symbol.casefold():
                        continue
                    if len(hits) == max_hits:
                        limited = True
                        break
                    hits.append(f"{name}:{line}: [{kind}] {symbol} — {signature}")
            except SyntaxError as exc:
                errors.append(f"{name}:{exc.lineno}: Python 语法错误：{exc.msg}")
            except (ValueError, OSError, UnicodeError, RecursionError) as exc:
                errors.append(f"{name}: symbols 读取/解析失败：{exc}")
            if limited:
                break
        note = "\n…（符号结果已截断，请缩小 path/glob/query 或增加 max_hits）" if limited else ""
        if scan_limited:
            note += f"\n…（扫描达到 {self.max_files} 个源码文件上限，结果可能不完整）"
        body = "\n".join(hits) or "没有找到匹配的符号。"
        if errors:
            return body + note, "\n".join(errors)
        return body + note, ""

    def grep(self, pattern: str, *, glob: str = "", max_hits: int = 60,
             literal: bool = False, context: int = 0) -> str:
        """按内容找。比让模型一个个猜文件名靠谱得多。"""
        if not pattern:
            return "要搜什么？"
        try:
            rx = re.compile(re.escape(pattern) if literal else pattern,
                            re.IGNORECASE if literal else 0)
        except re.error:
            rx = re.compile(re.escape(pattern))

        hits: list[str] = []
        for f in self.scan().files:
            if glob and not fnmatch.fnmatch(f.rel, glob) and not fnmatch.fnmatch(f.path.name, glob):
                continue
            try:
                if f.size > MAX_FILE_BYTES:
                    continue
                text = _decode(f.path.read_bytes())
            except OSError:
                continue
            lines = text.splitlines()
            for i, ln in enumerate(lines, 1):
                if rx.search(ln):
                    hits.append(f"{f.rel}:{i}: {ln.strip()[:160]}")
                    if context:
                        for j in range(max(0, i - context), min(len(lines), i + context)):
                            if j + 1 != i:
                                hits.append(f"{f.rel}:{j + 1}- {lines[j].strip()[:160]}")
                    if len(hits) >= max_hits:
                        break
            if len(hits) >= max_hits:
                break

        if not hits:
            return f"没找到匹配 {pattern!r} 的内容。"
        tail = f"\n…（结果已截断，共显示 {len(hits)} 条）" if len(hits) >= max_hits else ""
        return "\n".join(hits) + tail

    def list_dir(self, rel: str = "", *, depth: int = 2) -> str:
        """列目录。depth 控制往下看几层。"""
        try:
            base = self.resolve(rel) if rel else self.root
        except ValueError as exc:
            return str(exc)
        if not base.exists():
            return f"目录不存在：{rel or '.'}"
        if not base.is_dir():
            return f"{rel} 不是目录"

        lines = [f"{self.rel_of(base) or '.'}/"]
        count = [0]

        def walk(d: Path, level: int, prefix: str) -> None:
            if level > depth or count[0] > 200:
                return
            try:
                items = sorted(d.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
            except OSError:
                return
            for p in items:
                if p.name.startswith(".") or p.name in SKIP_DIRS:
                    continue
                if p.is_dir():
                    sub = sum(1 for _ in p.rglob("*") if _.is_file())
                    lines.append(f"{prefix}{p.name}/  （{sub} 个文件）")
                    count[0] += 1
                    walk(p, level + 1, prefix + "  ")
                else:
                    if p.suffix.lower() in BINARY_EXT:
                        continue
                    try:
                        size = p.stat().st_size
                    except OSError:
                        size = 0
                    lines.append(f"{prefix}{p.name}  ({_human(size)})")
                    count[0] += 1

        walk(base, 1, "  ")
        if count[0] > 200:
            lines.append("  …（条目太多，已截断）")
        return "\n".join(lines)


# ---------------------------------------------------------------- 工具


def _python_symbols(text: str) -> list[tuple[int, str, str, str]]:
    tree = ast.parse(text)
    result = []

    def visit(node: ast.AST, scope: str = "", parent_kind: str = "") -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{scope}.{child.name}" if scope else child.name
                if isinstance(child, ast.ClassDef):
                    kind = "class"
                    bases = [ast.unparse(base) for base in child.bases]
                    bases += [ast.unparse(kw) for kw in child.keywords]
                    signature = f"class {child.name}" + (f"({', '.join(bases)})" if bases else "")
                else:
                    kind = "method" if parent_kind == "class" else "function"
                    prefix = "async " if isinstance(child, ast.AsyncFunctionDef) else ""
                    signature = f"{prefix}def {child.name}({ast.unparse(child.args)})"
                    if child.returns:
                        signature += f" -> {ast.unparse(child.returns)}"
                result.append((child.lineno, kind, name, " ".join(signature.split())))
                visit(child, name, kind)
            else:
                visit(child, scope, parent_kind)

    visit(tree)
    return sorted(result)


def _js_symbols(text: str) -> list[tuple[int, str, str, str]]:
    # 屏蔽注释、字符串和模板字面量，但保留偏移/换行，防止其中的假声明命中。
    mask = re.sub(r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\[\s\S]|[^'\\])*'|"
                  r'"(?:\\[\s\S]|[^"\\])*"|`(?:\\[\s\S]|[^`\\])*`',
                  lambda m: re.sub(r"[^\r\n]", " ", m.group()), text)
    ident = r"[A-Za-z_$][\w$]*"
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    result: list[tuple[int, str, str, str]] = []
    seen: set[tuple[int, str]] = set()

    def add(start: int, end: int, kind: str, name: str) -> None:
        key = (start, name)
        if key not in seen:
            seen.add(key)
            result.append((bisect.bisect_right(starts, start), kind, name,
                           " ".join(text[start:end].strip().split())[:500]))

    def close(start: int, opening: str = "(", closing: str = ")") -> int:
        depth = 0
        for i in range(start, len(mask)):
            if mask[i] == opening:
                depth += 1
            elif mask[i] == closing:
                depth -= 1
                if depth == 0:
                    return i + 1
        return start

    def function_end(start: int) -> int:
        end = close(start)
        if end == start:
            return end
        # 返回类型里的对象花括号不应被当作函数体。
        tail = re.match(r"\s*:\s*", mask[end:])
        if tail:
            i = end + tail.end()
            if i < len(mask) and mask[i] == "{":
                i = close(i, "{", "}")
            while i < len(mask) and mask[i] not in "{;\n=":
                i += 1
            end = i
        return end

    declaration = re.compile(
        rf"\b(?:(?:export\s+(?:default\s+)?)?)(?:async\s+)?function\s*\*?\s*"
        rf"(?P<name>{ident})?\s*(?:<[^;{{}}\n]*>)?\s*(?P<args>\()")
    for m in declaration.finditer(mask):
        add(m.start(), function_end(m.start("args")), "function", m.group("name") or "default")

    class_rx = re.compile(rf"\b(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\b"
                          rf"\s*(?P<name>{ident})?[^;{{}}]*\{{")
    classes = []
    for m in class_rx.finditer(mask):
        name = m.group("name") or "default"
        body = m.end() - 1
        end = close(body, "{", "}")
        if end <= body:
            end = len(mask)
        classes.append((body, end, name))
        add(m.start(), body, "class", name)

    variable = re.compile(rf"\b(?:export\s+)?(?:const|let|var)\s+(?P<name>{ident})"
                          r"\s*(?::[^;=\n]+)?=\s*")
    for m in variable.finditer(mask):
        start = m.end()
        function = re.match(r"(?:async\s+)?function\s*\*?\s*(?:" + ident + r")?\s*\(", mask[start:])
        arrow = re.match(r"(?:async\s+)?(?:<[^;{}\n]+>\s*)?(?:\(|" + ident + r"\s*=>)", mask[start:])
        end = m.end()
        kind = "export" if mask[m.start():m.end()].startswith("export") else ""
        if function:
            end = function_end(start + function.end() - 1)
            kind = "function"
        elif arrow:
            pos = start + arrow.end() - 1
            if mask[pos] == "(":
                end = function_end(pos)
                follows = re.match(r"\s*=>", mask[end:])
                if follows:
                    end += follows.end()
                    kind = "function"
            else:
                end = start + arrow.end()
                kind = "function"
        if kind:
            add(m.start(), end, kind, m.group("name"))

    method_rx = re.compile(rf"(?:^|(?<=[{{}};\n]))[ \t]*"
                           rf"(?:(?:public|private|protected|static|abstract|readonly|override|async|get|set)\s+)*"
                           rf"\*?(?P<name>#?{ident})\s*\??\s*(?:<[^;{{}}\n]*>)?\s*(?P<args>\()")
    for body, end, owner in classes:
        for m in method_rx.finditer(mask, body + 1, end):
            # 只定位类直接成员，不把方法体里的调用或嵌套函数当成员。
            prefix = mask[body + 1:m.start()]
            if prefix.count("{") != prefix.count("}"):
                continue
            stop = function_end(m.start("args"))
            if re.match(r"\s*(?:\{|;|$)", mask[stop:]) and m.group("name") not in {"if", "for", "while", "switch", "catch"}:
                add(m.start() + len(m.group()) - len(m.group().lstrip()), stop,
                    "method", f"{owner}.{m.group('name')}")
        field_rx = re.compile(rf"(?:^|(?<=[{{}};\n]))[ \t]*(?:(?:public|private|protected|static|readonly)\s+)*"
                              rf"(?P<name>#?{ident})\s*(?::[^;=\n]+)?=\s*(?:async\s+)?(?P<args>\()")
        for m in field_rx.finditer(mask, body + 1, end):
            prefix = mask[body + 1:m.start()]
            stop = function_end(m.start("args"))
            arrow = re.match(r"\s*=>", mask[stop:])
            if prefix.count("{") == prefix.count("}") and arrow:
                add(m.start() + len(m.group()) - len(m.group().lstrip()), stop + arrow.end(),
                    "method", f"{owner}.{m.group('name')}")

    exports = re.compile(r"\bexport\s+(?:type\s+)?\{([^}]+)\}(?:\s*from\s*)?")
    for m in exports.finditer(mask):
        for part in m.group(1).split(","):
            names = re.findall(ident, part)
            if names:
                add(m.start(), m.end(), "export", names[-1])
    for m in re.finditer(r"\bexport\s+\*\s*(?:as\s+(" + ident + r")\s*)?from\b", mask):
        add(m.start(), m.end(), "export", m.group(1) or "*")
    for m in re.finditer(r"\b(?:module\.exports|exports\." + ident + r")\s*=", mask):
        add(m.start(), m.end(), "export", m.group().split("=")[0].strip())
    for m in re.finditer(r"\bexport\s+default\s+(" + ident + r")\s*(?=;|$)", mask):
        add(m.start(), m.end(), "export", "default")
    return sorted(result)


def _decode(raw: bytes) -> str:
    for enc in ("utf-8", "utf-8-sig", "gbk", "cp936", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if abs(n) < 1024:
            return f"{int(n)}{unit}" if unit == "B" else f"{n:.0f}{unit}"
        n /= 1024.0
    return f"{n:.0f}GB"


def find_project_root(start: Path) -> Path:
    """从某个目录往上找项目的根（有 .git / 依赖清单 / pyproject 的那一层）。

    为什么需要：用户说「改一下这个项目」时，当前目录可能在子目录里。
    一路往上找到根，模型才能看到完整结构。
    """
    marks = (".git", "pyproject.toml", "package.json", "Cargo.toml",
             "go.mod", "pom.xml", "build.gradle", "requirements.txt",
             "依赖.txt", "CMakeLists.txt")
    p = Path(start).resolve()
    for _ in range(8):
        if any((p / m).exists() for m in marks):
            return p
        if p.parent == p:
            break
        p = p.parent
    return Path(start).resolve()


__all__ = [
    "BINARY_EXT", "LANG_BY_EXT", "MAX_FILE_BYTES", "SKIP_DIRS",
    "FileInfo", "RepoMap", "Workspace", "find_project_root",
]
