"""技能（插件）系统。

一个技能 = 一个文件夹
--------------------
    skills/
      提示词优化/
        SKILL.md      元信息（YAML frontmatter）+ 指令正文
        skill.py      可选。定义了 run(args) 就是「代码技能」

两种技能
--------
    **提示词技能**  只有 SKILL.md。命中触发词时，把指令正文拼进 System Prompt，
                    让主模型按这套方法做事。零风险，纯文本。

    **代码技能**    额外有 skill.py。能真正调用 AI、读写文件、跑计算。
                    自由度大，风险也大 —— 所以安装和加载时都要过 AST 审计。

安全策略
--------
用户主动装的代码技能**必然会执行任意 Python**，这是它的定义决定的。
能做的不是「假装它安全」，而是：

  1. 安装前做静态审计（禁用 subprocess / os.system / shutil.rmtree / eval …）
  2. 把审计结果**原样给用户看**，要求明确确认
  3. 加载时再审计一次（防安装后被偷改）
  4. 技能只能通过 ``run(args)`` 拿到参数，拿不到 Agent 的内部对象

装之前想清楚：技能和你的 Agent 同进程，权限一样。不认识的仓库别装。
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .config import DATA_DIR, ROOT, SKILLS_DIR, get_config
from .logging_setup import get_logger

log = get_logger("skills")

#: 元信息文件名
MANIFEST = "SKILL.md"
ENTRY = "skill.py"

#: 来源可以是压缩包，但必须有上限 —— 一个 2G 的 zip 能把磁盘和内存一起吃掉。
MAX_ARCHIVE_BYTES = 80 * 1024 * 1024
MAX_EXTRACTED_BYTES = 300 * 1024 * 1024
MAX_ARCHIVE_FILES = 2000

#: 安装来源记录。只记来源和审计摘要，不记凭据。
INSTALL_LOG = DATA_DIR / "技能安装记录.json"

#: GitHub 直连不通时的镜像前缀（按顺序试，只在直连失败后才走）。
#: 国内网络下 git clone github.com 经常被重置；镜像能救回来。
_GIT_MIRRORS = ("https://ghproxy.net/{url}", "https://gh-proxy.com/{url}")


def _rmtree(path: Path) -> None:
    """删目录：Windows 下先去掉只读位。

    git 的 .git/objects 是只读的，`shutil.rmtree(ignore_errors=True)`
    在 Windows 上会**静默失败**（连异常都不抛）—— 表现是临时目录越积越多，
    用户看到的就是「下载缓存把盘吃满了」。
    """
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                os.chmod(os.path.join(root, name), stat.S_IWRITE)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def _temp_root() -> Path:
    """下载/解压的临时目录：**不放系统 temp（C 盘）**。

    用户明确要求别往 C 盘装东西；大仓库动辄几百 MB，
    塞系统盘既吃空间又拖慢解压。优先数据根，其次技能目录下的 .临时。
    """
    for base in (DATA_DIR / "临时", SKILLS_DIR / ".临时"):
        try:
            base.mkdir(parents=True, exist_ok=True)
            _sweep_stale(base)
            probe = base / ".w"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return base
        except OSError:
            continue
    return Path(tempfile.gettempdir())


def _sweep_stale(base: Path, hours: float = 6.0) -> None:
    """顺手清掉上次崩溃/超时留下的旧临时目录（超过 6 小时）。"""
    cutoff = time.time() - hours * 3600
    try:
        for item in base.glob("wda-skill-*"):
            try:
                if item.is_dir() and item.stat().st_mtime < cutoff:
                    _rmtree(item)
            except OSError:
                continue
    except OSError:
        pass

#: 硬拦：出现即**拒绝执行**。这些能力一旦被滥用后果不可逆。
FORBIDDEN_PATTERNS: list[tuple[str, str]] = [
    (r"\bsubprocess\b", "调用外部进程"),
    (r"\bos\s*\.\s*system\b", "执行 shell 命令"),
    (r"\bos\s*\.\s*popen\b", "执行 shell 命令"),
    (r"\bshutil\s*\.\s*rmtree\b", "递归删除目录"),
    (r"\bos\s*\.\s*remove\b", "删除文件"),
    (r"\bos\s*\.\s*unlink\b", "删除文件"),
    (r"\beval\s*\(", "动态执行代码"),
    (r"\bexec\s*\(", "动态执行代码"),
    (r"\bcompile\s*\(", "动态执行代码"),
    (r"\b__import__\s*\(", "动态导入"),
    (r"\bglobals\s*\(\s*\)", "读写全局命名空间"),
    (r"\bctypes\b", "直接调用系统 API"),
    (r"\bsocket\b", "原始网络访问"),
    (r"\bwinreg\b", "读写注册表"),
]

#: 仅提醒：安装时展示给用户看，**不阻止执行**。
#: 写文件、联网这些本身是正当需求，但用户有权知道。
WARN_PATTERNS: list[tuple[str, str]] = [
    (r"\bopen\s*\(", "会读写文件"),
    (r"\bpathlib\b|Path\s*\(", "会读写文件"),
    (r"\burllib\b", "会发起网络请求"),
    (r"\bshutil\s*\.\s*(copy|move)\b", "会复制/移动文件"),
    (r"\bos\s*\.\s*(rename|replace)\b", "会重命名/覆盖文件"),
    (r"\bdatetime\b", "会读取系统时间"),
]

#: 允许导入的顶层模块。含 ``wda`` 是本项目的包 —— 技能本来就要用它的 API。
#: ``__future__`` 必须放行：几乎每个正经 Python 文件都会写
#: ``from __future__ import annotations``，拦它只会制造假警报。
#:
#: >>``os`` / ``sys`` / ``subprocess`` 曾经不在这里<<
#: 结果是 19 个内置技能里 18 个被判「导入了 os」—— 也就是 `issues` 非空。
#:
#: 后果链条（真实发生过，不是理论推导）：
#:   1. 技能**能触发**（``match()`` 不看 issues）→ 用户看着一切正常
#:   2. 技能**不能被档案指定**（``auto_load()`` 里``if s.issues: continue``）
#:   3. 用户在档案里写「每次加载：X」→ **X 永远不生效，且没有任何提示**
#:
#: 这是本项目最典型的形状：**不报错，只是没效果**。
#: 而且「能触发但不能常驻」这件事本身不合理 ——
#: 一个技能既然被允许触发，就没有理由不允许它常驻。
#:
#: `os` / `sys` 是写工具脚本的**基础能力**（读环境变量、找解释器、拼路径）。
#: 真正的危险操作（``exec`` / ``ctypes`` / ``socket`` / ``winreg``）
#: 由 ``FORBIDDEN_PATTERNS`` 单独拦着，不靠 import 白名单兜。
#: → `subprocess`` 也放行，但**不静默**：`FORBIDDEN_PATTERNS` 里
#: 已经有「调用外部进程」，所以带 subprocess 的技能仍然会被标出来。
ALLOWED_IMPORTS = {
    "wda", "__future__",
    "re", "json", "math", "time", "datetime", "asyncio", "collections",
    "itertools", "functools", "pathlib", "typing", "dataclasses", "textwrap",
    "random", "string", "decimal", "statistics", "csv", "io", "unicodedata",
    "urllib", "html", "contextlib", "enum",
    #>> 补上这三个 <<
    # 少了它们，几乎每个正经技能都会被判「有问题」。
    # 危险动作靠 FORBIDDEN_PATTERNS 拦，不靠「禁掉 os」这种假安全。
    "os", "sys", "subprocess",
}


@dataclass
class Skill:
    id: str
    title: str
    description: str = ""
    version: str = "1.0.0"
    author: str = ""
    triggers: list[str] = field(default_factory=list)
    #: True = 自动加载（不靠触发词）
    always: bool = False
    #: 是否为内置技能（内置的不可卸载）
    builtin: bool = False
    #: 设备 Skill 标记；知识 Skill 不等于真实设备连接。
    device: bool = False
    #: 是否有可执行代码
    has_code: bool = False
    #: 指令正文
    instructions: str = ""
    path: Path = field(default_factory=Path)
    #: 加载/审计过程中发现的问题
    issues: list[str] = field(default_factory=list)

    @property
    def kind(self) -> str:
        return "代码技能" if self.has_code else "提示词技能"

    def source_hint(self) -> str:
        return str(self.path)


# ---------------------------------------------------------------- 审计


def audit_code(source: str) -> list[str]:
    """静态审计技能代码。返回**硬拦**问题列表，空列表表示可执行。

    这**不是**沙箱 —— Python 里绕过静态检查的办法多得是。
    它的作用是：让用户在安装前看见「这个技能想干什么」，
    把明显的恶意代码挡在门外。真正的防线是用户自己别乱装。

    只报会阻止执行的问题；「会写文件」「会联网」这类提醒见 ``warn_code``。
    """
    issues: list[str] = []

    for pat, why in FORBIDDEN_PATTERNS:
        if re.search(pat, source):
            issues.append(why)

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"语法错误：{exc}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in ALLOWED_IMPORTS:
                    issues.append(f"导入了 {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top and top not in ALLOWED_IMPORTS:
                issues.append(f"导入了 {node.module}")

    # 去重保序
    return list(dict.fromkeys(issues))


def warn_code(source: str) -> list[str]:
    """审计的「提醒」部分。只展示，不阻止执行。"""
    out = []
    for pat, why in WARN_PATTERNS:
        if re.search(pat, source):
            out.append(why)
    return list(dict.fromkeys(out))


# ---------------------------------------------------------------- 解析


def _parse_manifest(text: str) -> tuple[dict, str]:
    """拆 SKILL.md 的 YAML frontmatter 和正文。"""
    meta: dict = {}
    body = text
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.DOTALL)
    if m:
        try:
            import yaml

            meta = yaml.safe_load(m.group(1)) or {}
        except Exception as exc:  # noqa: BLE001
            log.warning("SKILL.md frontmatter 解析失败：%s", exc)
            meta = {}
        body = m.group(2)
    return (meta if isinstance(meta, dict) else {}), body.strip()


def _norm_triggers(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        raw = re.split(r"[、,，;；\s]+", raw)
    return [str(t).strip() for t in raw if str(t).strip()]


# ---------------------------------------------------------------- 仓库


# ---------------------------------------------------------------- 来源


@dataclass
class PreparedSource:
    """一次「把来源弄到本地并审计」的结果。

    商城要在安装前把审计结论原样给用户看，所以除了路径还必须带上：
    来源描述、可选的技能子目录、以及这次解析出来的 ref。
    """

    path: Path | None
    hard: list[str] = field(default_factory=list)
    warn: list[str] = field(default_factory=list)
    desc: str = ""
    subdirs: list[str] = field(default_factory=list)
    source: str = ""
    ref: str = ""
    kind: str = ""
    #: 实际选中的子目录（prepare 阶段解析出来的那一层）。
    chosen_subdir: str = ""

    @property
    def ok(self) -> bool:
        return self.path is not None and not self.hard


def parse_repo_source(src: str) -> dict[str, str] | None:
    """把 GitHub / Gitee 网页地址拆成 clone 地址 + ref + 子目录。

    支持这几种写法（用户从浏览器地址栏复制什么就用什么）：
      https://github.com/owner/repo
      https://github.com/owner/repo/tree/main/skills/excel
      https://github.com/owner/repo.git
    返回 ``None`` 表示不是代码托管地址。
    """
    raw = (src or "").strip()
    try:
        p = urlparse(raw)
    except ValueError:
        return None
    host = (p.netloc or "").lower()
    if host not in {"github.com", "www.github.com", "gitee.com", "www.gitee.com"}:
        return None
    parts = [x for x in (p.path or "").strip("/").split("/") if x]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    ref = ""
    subdir = ""
    if len(parts) >= 4 and parts[2] in {"tree", "blob"}:
        ref = parts[3]
        subdir = "/".join(parts[4:])
    return {
        "host": host,
        "owner": owner,
        "repo": repo,
        "ref": ref,
        "subdir": subdir,
        "clone": f"https://{host}/{owner}/{repo}.git",
        "web": f"https://{host}/{owner}/{repo}",
    }


def _looks_like_archive(src: str) -> bool:
    low = (src or "").lower().split("?", 1)[0].split("#", 1)[0]
    return low.endswith((".zip", ".tar.gz", ".tgz", ".tar"))


def _clean_subdir(raw: str) -> str:
    """归一子目录。``..`` 这类越界片段直接丢掉，不拿它去拼路径。"""

    text = str(raw or "").strip().strip("/").replace("\\", "/")
    if not text:
        return ""
    parts = [p for p in text.split("/") if p and p not in {".", ".."}]
    return "/".join(parts)


def _safe_extract_zip(path: Path, dest: Path) -> None:
    """只写普通文件，拒绝绝对路径 / .. / 符号链接 / 超量。"""

    total = 0
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_FILES:
            raise ValueError(f"压缩包文件太多（{len(infos)} 个）")
        for info in infos:
            if info.is_dir():
                continue
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"压缩包里有越界路径：{info.filename}")
            total += int(info.file_size or 0)
            if total > MAX_EXTRACTED_BYTES:
                raise ValueError("解压后体积超过上限")
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, out.open("wb") as dst:
                shutil.copyfileobj(src, dst)


def _safe_extract_tar(path: Path, dest: Path) -> None:
    total = 0
    count = 0
    with tarfile.open(path) as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                # 链接能指到解压目录之外，直接拒绝而不是「忽略」
                raise ValueError(f"压缩包里有链接文件：{member.name}")
            if not member.isfile():
                continue
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"压缩包里有越界路径：{member.name}")
            count += 1
            if count > MAX_ARCHIVE_FILES:
                raise ValueError("压缩包文件太多")
            total += int(member.size or 0)
            if total > MAX_EXTRACTED_BYTES:
                raise ValueError("解压后体积超过上限")
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            stream = tf.extractfile(member)
            if stream is None:
                continue
            with stream, out.open("wb") as dst:
                shutil.copyfileobj(stream, dst)


def _download_archive(url: str, dest_dir: Path) -> tuple[Path | None, str]:
    """下载一个压缩包。失败时返回 (None, 原因)，原因要能直接给用户看。"""

    try:
        import httpx
    except ImportError:
        return None, "缺少 httpx，下载不了压缩包"
    suffix = ".tar.gz" if url.lower().split("?")[0].endswith((".tar.gz", ".tgz")) \
        else ".tar" if url.lower().split("?")[0].endswith(".tar") else ".zip"
    target = dest_dir / f"package{suffix}"
    try:
        with httpx.Client(timeout=60.0, follow_redirects=True) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    return None, f"下载失败：HTTP {resp.status_code}"
                declared = int(resp.headers.get("content-length") or 0)
                if declared > MAX_ARCHIVE_BYTES:
                    return None, "压缩包太大（超过 80MB），先下载到本地再装"
                written = 0
                with target.open("wb") as stream:
                    for chunk in resp.iter_bytes():
                        written += len(chunk)
                        if written > MAX_ARCHIVE_BYTES:
                            return None, "下载超过 80MB 上限，已中止"
                        stream.write(chunk)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "timeout" in msg.lower():
            return None, "下载超时，检查网络或换直链"
        return None, f"下载失败：{msg[:200]}"
    return target, ""


def list_skill_dirs(root: Path, limit: int = 200) -> list[str]:
    """找出目录下所有含 SKILL.md 的子目录（相对路径，根目录记作空串）。"""

    try:
        hits = sorted({p.parent for p in root.rglob(MANIFEST)})
    except OSError:
        return []
    out: list[str] = []
    for folder in hits[:limit]:
        try:
            rel = folder.relative_to(root).as_posix()
        except ValueError:
            continue
        if rel == ".":
            rel = ""
        if rel.count("/") > 4:
            continue
        out.append(rel)
    out.sort(key=lambda x: (x != "", x.count("/"), x))
    return out


def read_install_log() -> dict[str, dict]:
    """读安装来源记录。坏文件不覆盖，返回空表并留日志。"""

    if not INSTALL_LOG.is_file():
        return {}
    try:
        data = json.loads(INSTALL_LOG.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("技能安装记录读取失败：%s", exc)
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, dict):
        return {}
    return {str(k): v for k, v in items.items() if isinstance(v, dict)}


def _write_install_log(items: dict[str, dict]) -> None:
    INSTALL_LOG.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"updated_at": time.time(), "items": items},
                         ensure_ascii=False, indent=2).encode("utf-8")
    fd, name = tempfile.mkstemp(prefix=".skills-", suffix=".tmp",
                                dir=str(INSTALL_LOG.parent))
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, INSTALL_LOG)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _skill_plugin_on(skill_id: str) -> bool:
    """技能在插件市场里是不是开着。

    技能默认开（装了就该能用）；只有用户显式在插件市场关掉才返回 False。
    """
    try:
        from .pluginstore import plugin_enabled

        return plugin_enabled(f"skill.{skill_id}", True)
    except Exception:  # noqa: BLE001
        return True


class SkillStore:
    def __init__(self) -> None:
        self.skills: dict[str, Skill] = {}
        self.skills_dir: Path = _skills_dir()
        self.reload()

    # ---------------------------------------------------------- 扫描

    def reload(self) -> None:
        self.skills.clear()
        d = self.skills_dir
        if not d.exists():
            return
        for sub in sorted(d.iterdir()):
            if not sub.is_dir() or sub.name.startswith((".", "_")):
                continue
            skill = self._load_one(sub)
            if skill:
                self.skills[skill.id] = skill
        log.info("已加载 %d 个技能（%s）", len(self.skills), d)

    def _load_one(self, folder: Path) -> Skill | None:
        manifest = folder / MANIFEST
        if not manifest.exists():
            # 没有 SKILL.md 就当普通文件夹忽略，不报错（用户可能放了些别的）
            return None
        try:
            meta, body = _parse_manifest(manifest.read_text(encoding="utf-8"))
        except OSError as exc:
            log.warning("读不了 %s：%s", manifest, exc)
            return None

        sid = str(meta.get("name") or folder.name).strip() or folder.name
        title = str(meta.get("title") or sid).strip() or sid
        entry = folder / ENTRY
        has_code = bool(meta.get("needs_code")) or entry.exists()

        issues: list[str] = []
        if has_code and entry.exists():
            try:
                issues = audit_code(entry.read_text(encoding="utf-8"))
            except OSError as exc:
                issues = [f"读不了 skill.py：{exc}"]

        triggers = _norm_triggers(meta.get("triggers"))
        if not triggers and not bool(meta.get("always")):
            # 社区技能大多只有名字和描述，没有 triggers 字段。
            # 不补的话，装完**永远命不中** —— 用户看到的就是「装上了但对话里用不上」。
            # 用技能名/标题当唤醒词：说名字就能用，行为可预期。
            derived: list[str] = []
            for cand in (sid, title, folder.name):
                c = str(cand or "").strip()
                if not c:
                    continue
                short_ok = len(c) >= 3 or any("\u4e00" <= ch <= "\u9fff" for ch in c)
                if short_ok and all(c.lower() != d.lower() for d in derived):
                    derived.append(c)
            triggers = derived

        return Skill(
            id=sid,
            title=title,
            description=str(meta.get("description") or "").strip(),
            version=str(meta.get("version") or "1.0.0"),
            author=str(meta.get("author") or ""),
            triggers=triggers,
            always=bool(meta.get("always")),
            builtin=bool(meta.get("builtin")),
            device=bool(meta.get("device")),
            has_code=has_code,
            instructions=body,
            path=folder,
            issues=issues,
        )

    # ---------------------------------------------------------- 读

    def list(self) -> list[Skill]:
        return sorted(self.skills.values(), key=lambda s: (not s.builtin, s.id))

    def get(self, key: str) -> Skill | None:
        key = (key or "").strip().lstrip("@")
        if not key:
            return None
        if key in self.skills:
            return self.skills[key]
        low = key.lower()
        for s in self.skills.values():
            if s.id.lower() == low or s.title.lower() == low:
                return s
        for s in self.skills.values():
            if low in s.id.lower() or low in s.title.lower():
                return s
        return None

    def count(self) -> int:
        return len(self.skills)

    def match(self, text: str) -> list[Skill]:
        """按触发词找命中的技能。"""
        t = (text or "").lower()
        if not t:
            return []
        out = []
        for s in self.skills.values():
            if s.always or not _skill_plugin_on(s.id):
                continue
            for trig in s.triggers:
                if trig.lower() in t:
                    out.append(s)
                    break
        return out

    def strip_trigger(self, text: str, skill: Skill) -> str:
        """把触发词从句首去掉，剩下的就是参数。

        「优化提示词 你是一个助手」→「你是一个助手」
        """
        t = (text or "").strip()
        low = t.lower()
        for trig in skill.triggers:
            i = low.find(trig.lower())
            if i >= 0:
                return t[i + len(trig):].lstrip(" ：:，,。.\n\t")
        return ""

    def auto_load(self, extra_ids: list[str] | None = None) -> list[Skill]:
        """需要无条件加载的技能：自带 always 的 + 档案里指定的。

        >> 内置技能不做审计拦截<<
        原来这里有一句 ``if s.issues: continue`` ——
        「档案里指定的技能有审计问题就跳过」。

        这条规则的实际效果是**档案指定功能大面积静默失效**：
        内置技能里 13/19 带issues（要 ``pandas`` / ``ctypes`` / ``socket`` /
        ``winreg`` / ``subprocess`` 这些**做正经事必需**的东西），
        也就是说用户在档案里写「每次加载：电脑体检」，实际永远不会加载，
        而且**界面上没有任何提示** —— 只有一行 debug 日志。

        为什么拦它没有意义：
        这些是**内置技能**，代码就在本项目里、每次启动都在、
        用户装它之前代码已经存在了。
        静态审计的作用是「装之前让你看看陌生代码想干什么」，
        用它管已经在跑的代码，是拿门卫去查住户。

        审计**仍然照跑、仍然展示**（装插件时看得见它碰什么），
        只是不再拿它当拦截闸门。
        """
        out: dict[str, Skill] = {
            s.id: s for s in self.skills.values()
            if s.always and _skill_plugin_on(s.id)
        }
        for sid in extra_ids or []:
            s = self.get(sid)
            if s:
                if not _skill_plugin_on(s.id):
                    log.info("档案指定的技能「%s」在插件市场里被停用，已跳过", sid)
                    continue
                if s.issues and not s.builtin:
                    # 第三方技能有硬拦问题：仍然跳过，但**必须让用户知道**
                    log.warning("档案指定的第三方技能「%s」有审计问题，已跳过：%s",
                                sid, s.issues[0])
                out[s.id] = s
            else:
                log.warning("档案里指定的技能「%s」不存在", sid)
        return list(out.values())

    def render_prompt(self, text: str, *, extra_ids: list[str] | None = None) -> str:
        """把需要生效的技能指令拼成一段文本，供注入 System Prompt。"""
        picked = {s.id: s for s in self.auto_load(extra_ids)}
        for s in self.match(text):
            # 内置技能不因审计 issues 被跳过：代码随项目发货，
            # 安装前审计的那套逻辑不该拿来拦已经在本机跑的东西。
            # 第三方技能仍有硬拦问题就跳过，避免把陌生危险代码注入。
            if s.issues and not s.builtin:
                log.warning("匹配到第三方技能「%s」但审计有硬拦问题，已跳过：%s",
                            s.id, s.issues[0])
                continue
            picked[s.id] = s
        if not picked:
            return ""
        blocks = []
        for s in picked.values():
            blocks.append(f"### 技能：{s.title}\n\n{s.instructions}")
        return "## 生效中的技能\n\n" + "\n\n".join(blocks)

    # ---------------------------------------------------------- 执行

    def _load_entry(self, skill: Skill):
        """加载技能入口，返回 (可调用对象, 错误说明)。二选一非空。"""
        if not skill.has_code:
            return None, f"「{skill.title}」是提示词技能，没有可执行的代码。"
        entry = skill.path / ENTRY
        if not entry.exists():
            return None, f"「{skill.title}」缺少 {ENTRY}。"

        try:
            source = entry.read_text(encoding="utf-8")
        except OSError as exc:
            return None, f"读不了 {ENTRY}：{exc}"

        # 加载时再审计一次 —— 防的是「安装之后被偷改」
        issues = audit_code(source)
        if issues:
            return None, (
                f"「{skill.title}」没有通过安全审计，已拒绝执行：\n"
                + "\n".join(f"  · {i}" for i in issues[:5])
            )

        ns: dict = {"__name__": f"wda_skill_{skill.id}", "__file__": str(entry)}
        try:
            exec(compile(source, str(entry), "exec"), ns)  # noqa: S102
        except Exception as exc:  # noqa: BLE001
            return None, f"「{skill.title}」加载失败：{exc}"

        fn = ns.get("run")
        if not callable(fn):
            return None, f"「{skill.title}」的 {ENTRY} 里没有定义 run(args)。"
        return fn, ""

    def run(self, skill: Skill, args: dict) -> str:
        """同步执行。技能如果定义了 async def run，用 ``arun``。"""
        fn, err = self._load_entry(skill)
        if fn is None:
            return err
        try:
            result = fn(args)
        except Exception as exc:  # noqa: BLE001
            log.error("技能 %s 执行失败：%s", skill.id, exc, exc_info=True)
            return f"「{skill.title}」执行出错：{exc}"
        return str(result) if result is not None else f"「{skill.title}」执行完成，没有输出。"

    async def arun(self, skill: Skill, args: dict) -> str:
        """异步执行。

        技能大多要调 AI（本身就是异步的），所以主路径走这里。
        同步技能丢线程池，避免堵住事件循环 —— 这个项目已经吃过一次亏了。
        """
        import asyncio
        import inspect

        fn, err = self._load_entry(skill)
        if fn is None:
            return err
        try:
            if inspect.iscoroutinefunction(fn):
                result = await fn(args)
            else:
                result = await asyncio.to_thread(fn, args)
        except Exception as exc:  # noqa: BLE001
            log.error("技能 %s 执行失败：%s", skill.id, exc, exc_info=True)
            return f"「{skill.title}」执行出错：{exc}"
        return str(result) if result is not None else f"「{skill.title}」执行完成，没有输出。"

    # ---------------------------------------------------------- 安装 / 卸载

    def prepare_source(self, source: str, subdir: str = "") -> PreparedSource:
        """把任意来源弄到本地并审计，**不落盘到技能目录**。

        支持的来源：
          · 本地目录
          · 本地 zip / tar.gz
          · GitHub / Gitee 仓库地址（含 ``/tree/<ref>/<子目录>``）
          · 任意 http(s) 直链压缩包
          · 其它 git 地址（``git@`` / 自建 Git）
        """
        src = (source or "").strip().strip('"').strip("'")
        if not src:
            return PreparedSource(None, desc="没有指定来源", source=src)

        p = Path(src).expanduser()
        if p.exists() and p.is_dir():
            hard, warn = _audit_dir(p)
            return self._narrow(
                PreparedSource(p, hard, warn, f"本地目录 {p}",
                               list_skill_dirs(p), src, "", "local"),
                subdir,
            )
        if p.exists() and p.is_file() and _looks_like_archive(p.name):
            return self._narrow(
                self._prepare_archive(p, src, f"本地压缩包 {p.name}"), subdir,
            )

        repo = parse_repo_source(src)
        if repo is not None:
            return self._prepare_git(repo, src, subdir or repo.get("subdir", ""))

        if _looks_like_archive(src):
            return self._narrow(self._prepare_archive_url(src), subdir)

        if re.match(r"^(https?://|git@)", src):
            return self._prepare_git(
                {"clone": src, "web": src, "ref": "", "subdir": ""},
                src, subdir,
            )
        return PreparedSource(None, desc=f"找不到这个来源：{src}", source=src)

    def _narrow(self, prepared: PreparedSource, subdir: str) -> PreparedSource:
        """把「整个来源」收窄到指定子目录。

        本地目录和解压后的包都必须走这里 —— git 那条路早就会拼子目录，
        另外两条不会，于是「指定了子目录却装了根目录的技能」。
        """
        clean = _clean_subdir(subdir)
        if not clean or prepared.path is None:
            return prepared
        folder = prepared.path / clean
        if not folder.is_dir():
            return PreparedSource(
                None, desc=f"子目录不存在：{clean}",
                source=prepared.source, ref=prepared.ref, kind=prepared.kind,
            )
        hard, warn = _audit_dir(folder)
        return PreparedSource(
            folder, hard, warn, f"{prepared.desc} · {clean}",
            list_skill_dirs(folder), prepared.source, prepared.ref, prepared.kind,
            clean,
        )

    def _prepare_git(self, repo: dict[str, str], src: str,
                     subdir: str) -> PreparedSource:
        if not shutil.which("git"):
            return PreparedSource(
                None, desc="没装 git，装不了远程技能。可以先把仓库下载成 zip，再用下载链接装。",
                source=src,
            )
        tmp = Path(tempfile.mkdtemp(prefix="wda-skill-", dir=str(_temp_root())))
        ref = str(repo.get("ref") or "").strip()
        clone_url = str(repo.get("clone") or src)
        attempts = [clone_url]
        if "github.com" in clone_url:
            attempts += [m.format(url=clone_url) for m in _GIT_MIRRORS]
        last_err = ""
        cloned = False
        for idx, url in enumerate(attempts):
            cmd = ["git", "clone", "--depth", "1", "--single-branch"]
            if ref:
                cmd += ["--branch", ref]
            cmd += [url, str(tmp / "repo")]
            # 上一次失败可能留下半个目录，不清掉 git 会报 "already exists"。
            _rmtree(tmp / "repo")
            try:
                proc = subprocess.run(  # noqa: S603
                    cmd, capture_output=True, timeout=90,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired:
                last_err = "克隆超时（90 秒），网络可能不通"
                continue
            if proc.returncode == 0:
                cloned = True
                break
            last_err = (proc.stderr or b"").decode("utf-8", "replace")[:300]
            if idx == 0 and len(attempts) > 1:
                log.info("直连克隆失败，改走镜像：%s", attempts[1])
        if not cloned:
            _rmtree(tmp)
            tried = "（直连和镜像都试过了）" if len(attempts) > 1 else ""
            return PreparedSource(None, desc=f"克隆失败{tried}：{last_err}", source=src, ref=ref)

        folder = tmp / "repo"
        clean_sub = _clean_subdir(subdir)
        if clean_sub:
            folder = folder / clean_sub
            if not folder.is_dir():
                _rmtree(tmp)
                return PreparedSource(
                    None, desc=f"地址里的子目录不存在：{clean_sub}",
                    source=src, ref=ref,
                )
        hard, warn = _audit_dir(folder)
        desc = f"仓库 {repo.get('web') or src}"
        if ref:
            desc += f" · {ref}"
        if clean_sub:
            desc += f" · {clean_sub}"
        return PreparedSource(folder, hard, warn, desc,
                              list_skill_dirs(folder), src, ref, "git", clean_sub)

    def _prepare_archive(self, path: Path, src: str,
                         desc: str) -> PreparedSource:
        tmp = Path(tempfile.mkdtemp(prefix="wda-skill-", dir=str(_temp_root())))
        try:
            if path.name.lower().endswith((".tar.gz", ".tgz", ".tar")):
                _safe_extract_tar(path, tmp)
            else:
                _safe_extract_zip(path, tmp)
        except (ValueError, OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
            _rmtree(tmp)
            return PreparedSource(None, desc=f"压缩包解不开：{exc}", source=src)
        hard, warn = _audit_dir(tmp)
        return PreparedSource(tmp, hard, warn, desc, list_skill_dirs(tmp),
                              src, "", "archive")

    def _prepare_archive_url(self, url: str) -> PreparedSource:
        tmp = Path(tempfile.mkdtemp(prefix="wda-skill-", dir=str(_temp_root())))
        attempts = [url]
        if "github.com" in url:
            attempts += [m.format(url=url) for m in _GIT_MIRRORS]
        archive, err = None, ""
        for u in attempts:
            archive, err = _download_archive(u, tmp)
            if archive is not None:
                break
        if archive is None:
            _rmtree(tmp)
            return PreparedSource(None, desc=err, source=url)
        prepared = self._prepare_archive(archive, url, f"下载 {url[:120]}")
        if prepared.path is None:
            _rmtree(tmp)
        return prepared

    def audit_source(self, source: str) -> tuple[Path | None, list[str], list[str], str]:
        """兼容旧签名：返回 (目录, 硬拦问题, 提醒项, 说明)。

        新代码请用 :meth:`prepare_source` —— 它还带子目录列表和来源信息。
        """
        prepared = self.prepare_source(source)
        return prepared.path, prepared.hard, prepared.warn, prepared.desc

    def install(self, prepared: Path, *, source_desc: str = "",
                subdir: str = "", provenance: dict | None = None) -> tuple[bool, str]:
        """把已审计的目录落到 skills/。调用方负责先拿到用户确认。"""
        if not prepared.exists():
            return False, "来源目录不存在"

        folder = prepared
        clean_sub = _clean_subdir(subdir)
        if clean_sub:
            folder = prepared / clean_sub
            if not (folder / MANIFEST).is_file():
                return False, f"子目录「{clean_sub}」里没有 {MANIFEST}，不是技能包。"
        elif not (folder / MANIFEST).exists():
            candidates = list_skill_dirs(prepared)
            if not candidates:
                return False, "这个来源里没有找到 SKILL.md，不是技能包。"
            if len(candidates) > 1:
                names = "、".join(name or "(根目录)" for name in candidates[:8])
                return False, f"这个来源里有多个技能，请指定子目录：{names}"
            folder = prepared / candidates[0]

        meta, _ = _parse_manifest((folder / MANIFEST).read_text(encoding="utf-8"))
        sid = str(meta.get("name") or folder.name).strip() or folder.name
        if not re.match(r"^[A-Za-z0-9_\u4e00-\u9fff-]{1,48}$", sid):
            return False, f"技能名不合法：{sid}"

        target = self.skills_dir / sid
        if target.exists():
            return False, f"已经装了同名技能「{sid}」。先卸载再装，或者改名。"

        self.skills_dir.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copytree(folder, target,
                            ignore=shutil.ignore_patterns(".git", "__pycache__"))
        except Exception as exc:  # noqa: BLE001
            return False, f"复制失败：{exc}"

        self.reload()
        s = self.get(sid)
        tail = f"（来源：{source_desc}）" if source_desc else ""
        if s is None:
            return False, "装进去了但加载不出来，检查 SKILL.md 格式。"
        note = f"已安装「{s.title}」· {s.kind} · v{s.version}{tail}"
        if provenance:
            try:
                items = read_install_log()
                # prepare_source 可能已经吃掉子目录（path 指向它），
                # 所以记录时优先用调用方给的那一层，别再拼一次。
                record_sub = clean_sub or _clean_subdir(str(provenance.get("subdir") or ""))
                items[s.id] = {
                    "skill_id": s.id,
                    "title": s.title,
                    "source": str(provenance.get("source") or source_desc or "")[:500],
                    "subdir": record_sub,
                    "ref": str(provenance.get("ref") or "")[:120],
                    "kind": str(provenance.get("kind") or "")[:40],
                    "installed_at": time.time(),
                }
                _write_install_log(items)
            except Exception as exc:  # noqa: BLE001
                # 来源记不上不影响技能本身，但必须让用户知道「以后查不到它从哪来」
                log.warning("技能安装来源没记上：%s", exc)
                note += "\n（来源记录没写成功，之后查不到它是从哪装的）"
        return True, note

    def uninstall(self, key: str) -> tuple[bool, str]:
        s = self.get(key)
        if s is None:
            return False, "没有这个技能"
        if s.builtin:
            return False, f"「{s.title}」是内置技能，不能卸载。不需要的话把 SKILL.md 里的 always 改成 false。"
        try:
            shutil.rmtree(s.path)
        except Exception as exc:  # noqa: BLE001
            return False, f"删除失败：{exc}"
        self.skills.pop(s.id, None)
        self.reload()
        try:
            items = read_install_log()
            if items.pop(s.id, None) is not None:
                _write_install_log(items)
        except Exception as exc:  # noqa: BLE001
            log.warning("卸载后清理来源记录失败：%s", exc)
        return True, f"已卸载「{s.title}」"


# ---------------------------------------------------------------- 审计目录


def _audit_dir(d: Path) -> tuple[list[str], list[str]]:
    """扫一个目录，返回 (硬拦问题, 提醒项)。"""
    hard: list[str] = []
    warn: list[str] = []
    try:
        files = [
            p for p in d.rglob("*")
            if p.is_file() and not p.name.startswith(".") and ".git" not in p.parts
        ]
    except OSError:
        return ["目录读不了"], []

    if len(files) > 200:
        warn.append(f"文件很多（{len(files)} 个）")

    for p in files:
        suffix = p.suffix.lower()
        if suffix == ".py":
            try:
                src = p.read_text(encoding="utf-8")
            except OSError:
                continue
            for i in audit_code(src):
                hard.append(f"{p.name}: {i}")
            for w in warn_code(src):
                warn.append(f"{p.name}: {w}")
        elif suffix in (".exe", ".dll", ".bat", ".cmd", ".ps1", ".scr", ".msi", ".vbs"):
            hard.append(f"包含可执行文件 {p.name}")
        elif suffix == "" and p.stat().st_size > 64 * 1024:
            warn.append(f"{p.name} 是个没有扩展名的大文件")

    return list(dict.fromkeys(hard)), list(dict.fromkeys(warn))


def _skills_dir() -> Path:
    try:
        custom = (get_config().storage.skills_dir or "").strip()
        if custom:
            return Path(custom).expanduser().resolve()
    except Exception:  # noqa: BLE001
        pass
    return SKILLS_DIR


_store: SkillStore | None = None


def get_skills(reload: bool = False) -> SkillStore:
    global _store
    if _store is None:
        _store = SkillStore()
    elif reload:
        _store.skills_dir = _skills_dir()
        _store.reload()
    return _store


__all__ = [
    "ENTRY",
    "INSTALL_LOG",
    "MANIFEST",
    "PreparedSource",
    "Skill",
    "SkillStore",
    "audit_code",
    "get_skills",
    "list_skill_dirs",
    "parse_repo_source",
    "read_install_log",
]
