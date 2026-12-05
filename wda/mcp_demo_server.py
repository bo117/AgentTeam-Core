"""自带的 MCP server —— 项目自己的文件系统能力 + 链路自检工具。

为什么要有它：MCP 是**第三方进程协议**，写完客户端不真跑一遍等于没写。

三组工具：
    链路自检  echo / now —— 验证参数传递与「真做了点事」
    文件操作  make_dir / write_file / list_dir / read_file
    识别      identify_path —— 判断某个东西是什么（文件/目录/可执行程序/…）

**权限不是摆设，但三种权限是三套**（2026-10-20 定稿）：

    写（make_dir / write_file）   → screen_write_path  白名单
    读内容（read_file / list_dir）→ screen_read_path   黑名单（只挡密钥/凭据）
    只判类型（identify_path）     → screen_stat_path   黑名单（不读内容）

>> 别再把它们合并 <<
第一版图省事让读也走写白名单，`C:\\Windows`、`C:\\Program Files`
全被拒 —— 「识别一个东西是不是软件」当场报废。写管的是「会不会破坏」，
读管的是「会不会泄露」，两个问题，两套答案。

MCP server 是独立进程，它自己的权限检查形同虚设 —— 真正的边界在调用它
之前已经过一遍了，这里再过一遍是防「配置里塞了个越界路径」。

不要把它当产品功能，它是「让 Agent 能用 MCP 真的操控电脑」的样板实现：
新建一个 server 只要照这个写，再在面板里指过来就行。
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

try:
    # MCP 2.x 把 FastMCP 改名成 MCPServer；1.x 才是 FastMCP。
    # 两个都试一遍 —— 本机装的是 2.x，别写死一个。
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # pragma: no cover - 兼容 1.x
    from mcp.server.fastmcp import FastMCP as _Server

app = _Server("wda-selfcheck")

#: 项目根（wda/ 的上一级），相对路径按它解析
_ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]


def _resolve(raw: str) -> Path:
    """相对路径按项目根解析，绝对路径直接用（和 config 里的约定一致）。"""
    p = Path(str(raw)).expanduser()
    if not p.is_absolute():
        p = (_ROOT / p).resolve()
    else:
        p = p.resolve()
    return p


def _screen_write(target: Path) -> Path:
    """写入类路径过安全边界。越界就说人话，别静默放行。"""
    from wda.security import get_gate

    return get_gate().screen_write_path(str(target))


def _deny_text(exc: Exception, verb: str) -> str:
    """把边界异常说成人话，且**不重复前缀**。

    踩过：`screen_read_path` 自己抛的就是「拒绝读取：…」，
    调用处再套一层就变成「拒绝读取：拒绝读取：…”。
    """
    text = str(exc).strip()
    return text if text.startswith("拒绝") else f"拒绝{verb}：{text}"


def _screen_read(target: Path) -> Path:
    """读取类路径过**读**边界（不是写边界）。

    >> 2026-10-20 教训：读和写不能共用一套范围 <<
    第一版图省事，直接调 `screen_write_path` —— 于是
    `C:\\Windows\\System32`、`C:\\Program Files` 全被拒，
    「识别一个东西是不是软件」这条刚上线的能力当场报废。
    写问的是「能不能在它下面建」，读问的是「能不能看内容」，
    两回事。读走 `screen_read_path`：白名单更宽，
    但密钥/凭据目录在那边硬排除。
    """
    from wda.security import get_gate

    return get_gate().screen_read_path(str(target))


def _screen_stat(target: Path) -> Path:
    """只 stat 不读内容（identify_path 专用）。见 security.screen_stat_path。"""
    from wda.security import get_gate

    return get_gate().screen_stat_path(str(target))


# -------------------------------------------------------------- 链路自检


@app.tool()
def echo(text: str) -> str:
    """把传入的文本原样返回。用来验证参数有没有正确传到位。"""
    return f"echo: {text}"


@app.tool()
def now() -> str:
    """返回服务器当前时间。用来验证这不只是空壳。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# -------------------------------------------------------------- 文件操作


@app.tool()
def make_dir(path: str) -> str:
    """新建文件夹（含多级父目录，已存在不算错）。

    路径可相对（按项目根解析）或绝对。越界会被安全边界拦下并说明原因。
    """
    target = _resolve(path)
    try:
        target = _screen_write(target)
    except Exception as exc:  # noqa: BLE001 - 要把原因回给模型
        return _deny_text(exc, "创建")
    existed = target.exists()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"创建失败：{exc}"
    return f"{'已存在，未改动' if existed else '已创建'}目录：{target}"


@app.tool()
def write_file(path: str, content: str, overwrite: bool = True) -> str:
    """把文本写进文件（父目录不存在会自动建）。

    content 是完整文件内容，不是片段。要追加请自己把旧内容读出来再拼。
    路径越界会被安全边界拦下并说明原因。
    """
    target = _resolve(path)
    try:
        target = _screen_write(target)
    except Exception as exc:  # noqa: BLE001
        return _deny_text(exc, "写入")
    if target.exists() and not overwrite:
        return f"未写入（overwrite=false）：{target} 已存在"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")
    except OSError as exc:
        return f"写入失败：{exc}"
    n = len(str(content).encode("utf-8"))
    return f"已写入 {target}（{n} 字节，{len(str(content).splitlines())} 行）"


@app.tool()
def read_file(path: str, max_bytes: int = 200_000) -> str:
    """读一个文本文件的内容（默认最多 200KB，截断会说明）。"""
    target = _resolve(path)
    try:
        target = _screen_read(target)
    except Exception as exc:  # noqa: BLE001
        return _deny_text(exc, "读取")
    if not target.exists():
        return f"读不到：{target} 不存在"
    if target.is_dir():
        return f"读不到：{target} 是目录，不是文件"
    try:
        # >> 必须真「只读前 N 字节」<<
        # 原来写的是 `target.read_bytes()[: max_bytes]` —— 切片在前、
        # 截断在后：先把**整个文件**读进内存再砍。读一个 500MB 日志
        # 就是白占 500MB 内存，读 2GB 会直接把进程打死。
        # `open().read(n)` 才是真正按需读。
        with target.open("rb") as fh:
            data = fh.read(int(max_bytes))
    except OSError as exc:
        return f"读取失败：{exc}"
    text = data.decode("utf-8", errors="replace")
    # 判「有没有截断」用 stat，不再把整个文件读第二遍。
    # >> 原来写的是 `len(target.read_bytes())`，等于为了数个数
    #    把大文件整个再读进内存一次 <<
    try:
        total = target.stat().st_size
    except OSError:
        total = len(data)
    tail = (f"\n（已截断，只读了前 {len(data)} 字节，"
            f"全文约 {total} 字节）") if total > len(data) else ""
    return text + tail


@app.tool()
def list_dir(path: str = ".", limit: int = 200) -> str:
    """列一个目录下的条目（文件/子目录各一行，子目录带 / 结尾）。"""
    target = _resolve(path)
    try:
        target = _screen_read(target)
    except Exception as exc:  # noqa: BLE001
        return _deny_text(exc, "列出")
    if not target.is_dir():
        return f"列不了：{target} 不是目录"
    try:
        items = sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except OSError as exc:
        return f"列出失败：{exc}"
    if not items:
        return f"{target} 是空的"
    lines = []
    for p in items[: int(limit)]:
        kind = "/" if p.is_dir() else ""
        size = "" if p.is_dir() else f"  {p.stat().st_size}B"
        lines.append(f"{kind}{p.name}{size}")
    more = f"\n（只列了前 {limit} 项，共 {len(items)} 项）" if len(items) > limit else ""
    return f"{target}\n" + "\n".join(lines) + more


# -------------------------------------------------------------- 识别

#: 靠扩展名认软件的表。**只做初判**，认不出就说认不出。
_SOFTWARE_EXT = {
    ".exe": "Windows 可执行程序",
    ".msi": "Windows 安装包",
    ".bat": "批处理脚本",
    ".cmd": "命令行脚本",
    ".ps1": "PowerShell 脚本",
    ".py": "Python 脚本",
    ".js": "JavaScript 脚本",
    ".app": "macOS 应用程序",
    ".dmg": "macOS 磁盘镜像",
    ".apk": "Android 安装包",
    ".jar": "Java 程序",
    ".lnk": "Windows 快捷方式",
}

_DOC_EXT = {".txt", ".md", ".docx", ".pdf", ".xlsx", ".pptx", ".csv"}
_MEDIA_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp3", ".mp4", ".wav", ".mov"}
_CODE_EXT = {".html", ".css", ".ts", ".tsx", ".jsx", ".json", ".c", ".cpp", ".go", ".rs", ".go"}


@app.tool()
def identify_path(path: str) -> str:
    """判断某个路径是什么：目录 / 可执行程序 / 快捷方式 / 文档 / 代码 / 媒体。

    只做识别，不执行、不移动、不删除 —— 认出是程序也不代表能安全运行。
    """
    target = _resolve(path)
    try:
        # 只 stat、不读内容 —— 识别软件必须能看 Program Files / Windows，
        # 但不能顺手把文件内容读出来。两道闸门分开就是这个意思。
        target = _screen_stat(target)
    except Exception as exc:  # noqa: BLE001
        return _deny_text(exc, "识别")
    if not target.exists():
        near = ""
        parent = target.parent
        if parent.is_dir():
            names = [p.name for p in parent.iterdir()][:20]
            near = f"\n同一目录下有：{', '.join(names)}"
        return f"识别不了：{target} 不存在（可能拼错了，或不在本机）。{near}"

    if target.is_dir():
        try:
            kids = list(target.iterdir())
        except OSError:
            kids = []
        files = sum(1 for p in kids if p.is_file())
        dirs = len(kids) - files
        total = sum(p.stat().st_size for p in kids if p.is_file())
        return (f"这是文件夹：{target.name}\n"
                f"里面有 {files} 个文件、{dirs} 个子目录，"
                f"文件合计 {total/1024:.1f} KB。")

    ext = target.suffix.lower()
    size = target.stat().st_size
    kind = ""
    if ext in _SOFTWARE_EXT:
        kind = _SOFTWARE_EXT[ext]
        if ext == ".lnk":
            kind += "（双击才会运行指向的程序）"
        elif ext in {".exe", ".app"}:
            kind += "（可直接运行的程序）"
        elif ext in {".bat", ".cmd", ".ps1", ".py", ".js", ".jar"}:
            kind += "（需要解释器/运行时，不是双击即用的成品）"
    elif ext in _DOC_EXT:
        kind = "文档"
    elif ext in _MEDIA_EXT:
        kind = "图片/音视频"
    elif ext in _CODE_EXT:
        kind = "代码文件"

    lines = [f"这是文件：{target.name}", f"大小：{size/1024:.1f} KB"]
    lines.append(f"类型：{kind}" if kind else "类型：认不出（扩展名不常见）")
    if ext == ".exe":
        lines.append("注意：这是可执行程序。运行它等于让它动这台电脑，"
                     "请确认来源可信再双击。")
    return "\n".join(lines)


if __name__ == "__main__":
    app.run(transport="stdio")
