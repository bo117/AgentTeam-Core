"""安全闸门：所有有副作用的动作都必须先过这里。

三级策略
--------
- SAFE   : 纯读取，直接执行
- HIGH   : 不可逆/影响系统 -> 挂起，要求用户回「确认执行」/「取消」
- BLOCKED: 命中黑名单 -> 直接拒绝，不给确认机会

二次确认是状态机式的：高危动作被挂起后，用户的下一条消息先被拦截判断是
确认/取消，而不是被当成新指令解析。这样「删除文件」这类操作不可能被一句
误触的消息带过。
"""

from __future__ import annotations

import copy
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ROOT, get_config
from .logging_setup import get_logger
from .schemas import Risk
from .textfmt import kv_block

log = get_logger("security")

CONFIRM_WORDS = {"确认", "确认执行", "确定", "yes", "y", "ok", "好", "可以", "执行", "同意"}
CANCEL_WORDS = {"取消", "不", "否", "no", "n", "算了", "别", "不要", "停止", "撤销"}


#: 动作名 -> 风险类别。
#:
#: 存在的意义：配置文件里写「run_command」比写「cmd.run」更像人话，
#: 但代码里的动作名是带点号的。**两边名字对不上会导致高危动作被误判为安全**
#: —— 这是踩过的真实缺陷（`cmd.run` 不在 confirm_actions 里，于是直接执行了）。
#: 所以这张映射表是强制的：任何一个有副作用的动作都必须在这里登记。
ACTION_RISK_TAGS: dict[str, str] = {
    "cmd.run": "run_command",
    "app.close": "kill_process",
    # ---- 这两个漏了很久（2026-10-15 扫描才找到）----
    # app.open = 真的会在屏幕上弹出窗口；
    # recycle.restore = 从回收站把东西搬回来，**可能覆盖现有文件**。
    # 都没登记 → 模型直接调就绕过了检查，静默失效。
    # 两者后果都可见可逆，所以进了「完全访问可关」那一档。
    "app.open": "open_app_window",
    "recycle.restore": "restore_from_recycle",
    "fs.delete": "delete_path",
    # ---- 写入类（2026-10-15 加）----
    # 为什么登记：这两个动作**确实会改变磁盘状态**。
    # 不登记的后果（和当初 cmd.run 一样）：模型通过原生工具调用
    # 直接发出去，**绕过范围检查和二次确认**。
    # 「建文件夹没风险」是错的 —— 它能把文件建到任意可写位置，
    # 「移动」更是能覆盖既有文件。
    "fs.mkdir": "create_folder",
    # 写文件（2026-10-21 新增动作）：能建也能**覆盖**，按覆盖算风险。
    # 有闸门限制可写根目录，所以归「可见可逆」这一档，不强制每次确认。
    "fs.write": "overwrite_file",
    "fs.move": "move_path",
    "fs.overwrite": "overwrite_file",
    "fs.patch": "patch_files",
    "ppt.export_pdf": "export_pdf_overwrite",
    "excel.write_cells": "write_cell_bulk",
    # ---- 电脑操控（2026-10-13 加）----
    # 为什么登记：这些动作能**真的改变别人电脑上的一切**。
    # `gui.type` 往微信输入框里打字然后 gui.key 按回车 = 发出一条消息，
    # 消息可能带错内容、发错人 —— 且不可撤回。
    # 不登记的后果（和当初 cmd.run 一样）：模型通过原生工具调用
    # 直接发出去，**绕过二次确认**。
    "gui.type": "desktop_type",
    "gui.key": "desktop_key",
    "gui.click": "desktop_click",
    "gui.click_at": "desktop_click",
    "gui.drag": "desktop_drag",
    "gui.scroll": "desktop_scroll",
    "gui.focus": "desktop_focus",
    "gui.windows": "desktop_windows",
    "gui.controls": "desktop_windows",
    # 覆盖写文件是不可逆的：写回去的文件内容没了，本机没有撤销手段。
}

#: 需要确认的动作名（代码侧兜底，不依赖用户配置是否写对）
#:
#: >> 2026-10-13 这里原本写的是 frozenset(ACTION_RISK_TAGS)，是错的 <<
#: 那样写意味着**每一个登记过的动作都永远强制确认** ——
#: 而我把 9 个 gui.* 动作全登记进去了，于是「完全访问」对它们完全无效，
#: 用户开了权限却发现操控浏览器照样弹框，那比没开还气人。
#:
#: 正确的划分是三档：
#:   ALWAYS_CONFIRM（永远不免）—— 不可逆、且错了就没法挽回的：
#:       删文件、跑命令、结束进程、覆盖文件。
#:       这几条**不管配置怎么写都要问**。用户配错了也有兜底。
#:   可关闭的（受「完全访问」控制）：
#:       读文件、列目录、截图、操控鼠标键盘、调用 MCP 工具 ——
#:       后果可见可逆，用户自己盯着屏幕就知道对不对。
#:   只读命令白名单：本来就不问。
#:
#: 为什么 gui.* 归第二档：打字 + 回车确实能发出不可撤回的消息，
#: 但那是**组合**出来的风险，不是单次动作的风险 ——
#: 而且用户在屏幕上看得见自己发出了什么。
#: 万一 AI 走错了，用户当场就能在微信里撤回/删除。
#:
#: 想更稳的用户可以自己在配置里把 gui_* 也写进 confirm_actions。
#: >> 用户 2026-10-13 的要求：删除和杀进程也别每次都问 <<
#:
#: 原话：「删除，命令，杀进程，永远可以问，永远不用问，
#: 除非是很高压的，比如说格式化某个磁盘这种。」
#:
#: 这个要求合理 —— 但前提是**删除能恢复**。
#: 原来 `fs.delete` 是真删（`shutil.rmtree` / `unlink`），
#: 不可逆，所以它必须问：误删一次用户就找不回来了。
#:
#: 现在 `delete_path` 改成**移到回收站**（`数据/回收站/`），
#: 说一句「恢复 xxx」就能捞回来 —— 可恢复的东西没理由每次拦一下。
#:
#: 所以这三条从硬底线里移出来了：
#:   fs.delete / delete_path → 可恢复，不用问
#:   cmd.run / run_command  → 只读命令本来就不问；有副作用的按命令内容判
#:   kill_process           → 进程停了可以再开
#:
#: **留在硬底线里的只有真正不可逆的**：
#:   overwrite_file（覆盖后原内容没了）
#:   patch_files（批量改文件）
#:   格式化磁盘那类（走 cmd.run，会被命令特征挡住）
#:
#: 这不是放松安全，是把「不可逆」和「可恢复」分开 ——
#: 对可恢复的反复确认是骚扰，对不可逆的不确认才是漏洞。
ALWAYS_CONFIRM: frozenset[str] = frozenset({
    "overwrite_file", "patch_files", "fs.patch",
})

#: 低于此格数的写入不算「批量」，不触发确认（改一个单元格不该弹确认）
BULK_WRITE_THRESHOLD = 50


def closable_actions() -> set[str]:
    """「可关闭」那一档的全部动作名（受权限档位控制的那批）。"""
    return {str(v) for v in ACTION_RISK_TAGS.values()} - set(ALWAYS_CONFIRM)


def effective_mode(cfg: Any) -> str:
    """解析三档权限：strict / smart / full。

    显式配置了 mode 就用它；没配（旧配置）按 confirm_actions 推断——
    空清单 = full（最高权限），非空 = smart。旧行为原样保留。
    """
    raw = str(getattr(cfg, "mode", "") or "").strip().lower()
    if raw in ("strict", "smart", "full"):
        return raw
    return "full" if not list(getattr(cfg, "confirm_actions", None) or []) else "smart"


#: 档案里写的「禁止：xxx」——中文关键词到实际命令特征的映射。
#:
#: 为什么需要这张表：档案里写的是人话（「禁止安装软件」），
#: 而实际要拦的是 `winget install xxx`。只做字符串包含匹配是拦不住的，
#: 那样「禁止安装软件」就成了一句摆设 —— 比不写更糟，
#: 因为用户以为自己被保护了。
_DENY_SYNONYMS: dict[str, tuple[str, ...]] = {
    "安装软件": (r"\b(?:winget|choco|scoop)\s+install\b", r"\bmsiexec\b", r"\bsetup\.exe\b"),
    "装软件": (r"\b(?:winget|choco|scoop)\s+install\b", r"\bmsiexec\b"),
    "修改注册表": (r"\breg\s+(?:add|delete|import)\b", r"\bwinreg\b"),
    "改注册表": (r"\breg\s+(?:add|delete|import)\b",),
    "关机": (r"\bshutdown\b",),
    "重启": (r"\bshutdown\b", r"\brestart-computer\b"),
    "删除文件": (r"\bdel\b", r"\bremove-item\b", r"\bos\.remove\b"),
    "改系统设置": (r"\bnetsh\b", r"\bpowercfg\b", r"\bbcdedit\b"),
    "装驱动": (r"\bpnputil\b",),
    "改环境变量": (r"\bsetx\b", r"\[Environment\]::SetEnvironmentVariable"),
    "任务计划": (r"\bschtasks\b",),
    "防火墙": (r"\bnetsh\s+advfirewall\b",),
}


@dataclass
class PendingAction:
    session_key: str
    action: str
    params: dict[str, Any]
    risk: Risk
    description: str
    mode: str = "system"
    operation_id: str = ""
    #: 确认必须绑定发起动作时的员工身份，避免身份切换后继续执行旧动作。
    employee_id: str = ""
    confirmation_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    created_at: float = field(default_factory=time.time)
    ttl: int = 120

    @property
    def expired(self) -> bool:
        return (time.time() - self.created_at) > self.ttl

    def prompt(self) -> str:
        """给用户看的确认请求。信息密度优先：一列标签一列值，扫一眼就够。"""
        # >> gui.* 动作的目标不在前三个 key 里 <<
        # 原来只认 command/target/path。电脑操控用的是
        # text（打字内容）、control（控件名）、keys（按键）——
        # 不加的话确认框里「目标」是空的，用户只看到「操作 gui.type」，
        # **不知道它要打什么字**。打字发消息这类动作，
        # 确认框必须显示内容，否则确认就没有意义。
        target = (
            self.params.get("command")
            or self.params.get("target")
            or self.params.get("path")
            or self.params.get("text")
            or self.params.get("control")
            or self.params.get("keys")
            or self.params.get("direction")
            or ""
        )
        pairs: list[tuple[str, str]] = [
            ("操作", self.action),
            ("说明", self.description.splitlines()[0]),
        ]
        if target:
            pairs.append(("目标", str(target)[:200]))
        pairs.append(("有效期", f"{self.ttl} 秒"))

        if self.mode == "coding":
            pairs.append(("编号", self.confirmation_id))
            if self.action == "fs.patch":
                for index, item in enumerate(self.params.get("files", []), 1):
                    pairs.extend([
                        (f"文件 {index}", str(item.get("operation", "未知操作"))),
                        ("完整路径", str(item.get("path", ""))),
                        ("当前 SHA256", str(item.get("current_sha256") or "不存在")),
                        ("目标 SHA256", str(item.get("new_sha256") or "不存在")),
                    ])
                pairs.append(("提交方式", "逐文件提交，尽力回滚；非跨文件 crash-safe 事务"))
            for key, label in (("cwd", "工作目录"), ("version", "目标版本"),
                               ("current_sha256", "当前校验"), ("restore_sha256", "恢复校验")):
                if key in self.params:
                    pairs.append((label, str(self.params[key])))
            for key, label in (("find", "原文"), ("replace", "替换为"), ("content", "写入内容")):
                if key in self.params:
                    pairs.append((label, str(self.params[key])[:4000]))
        confirm_text = f"确认执行 {self.confirmation_id}" if self.mode == "coding" else "确认执行"
        return (
            "需要确认：高危操作\n\n"
            + kv_block(pairs)
            + f"\n\n回复「{confirm_text}」继续，回复「取消」放弃。"
        )


class BlockedError(RuntimeError):
    """命中黑名单，直接拒绝。"""


class NeedConfirmError(RuntimeError):
    """需要二次确认，携带挂起的动作。"""

    def __init__(self, pending: PendingAction) -> None:
        super().__init__(pending.prompt())
        self.pending = pending


def _abs_root(raw: str) -> Path:
    """把配置里的一条白名单根变成绝对路径。

    配置里两种写法都有：
      · `数据/工作区`      —— 相对项目根
      · `C:/Users/x/Desktop` —— 已经是绝对路径
    不做这个转换的话，绝对路径那条会被当成
    `ROOT / "C:/Users/x/Desktop"` 拼成 nonsense，
    `relative_to` 永远失败 —— 表现为「桌面明明在白名单里但被拒」。
    """
    p = Path(raw).expanduser()
    return p.resolve() if p.is_absolute() else (ROOT / p).resolve()


#: 读取时**硬排除**的目录（小写、正斜杠）。
#: 为什么是黑名单而不是只靠白名单收窄：
#: 读白名单为了「识别软件 / 排查软件起不来」必须放到用户主目录，
#: 而 .ssh / .aws 这些恰好就在主目录里。
#: 白名单放多宽是便利问题，这几条是硬底线，不跟配置走。
#:
#: >> 判据用「路径分段」而不是子串 <<
#: 第一版写的是 `"/cookies" in path`，于是 D:\项目\cookies\说明.md
#: 这种完全无关的目录也被拦了 —— 子串匹配会被普通文件名误伤。
#: 现在按目录名逐段比，命中一段才拒。
_READ_DENY_DIRS: tuple[str, ...] = (
    # 这几个名字本身就是「放秘密的地方」，出现在任何位置都不该给模型读
    ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker",
)
#: 这些文件名本身是凭据容器（大小写不敏感，按文件名精确比）
_READ_DENY_FILES: tuple[str, ...] = (
    "ntuser.dat", "login data", "cookies", "id_rsa", "id_ed25519",
    "web data", "local state", "登录数据",
)
#: 这些目录名**单独出现不算**，必须配合父目录才知道是不是凭据库。
#: （`D:\项目\profiles\config.json` 是正常的；`.../Mozilla/Firefox/Profiles/x`
#:   才是浏览器配置。用「任意路径段相等」会误伤一大片。）
_READ_DENY_PAIRS: tuple[tuple[str, str], ...] = (
    ("microsoft", "credentials"),
    ("google", "user data"),
    ("chromium", "user data"),
    ("microsoft", "user data"),
    ("firefox", "profiles"),
    ("mozilla", "profiles"),
)


def read_denied(p: Path) -> str:
    """这个路径是否落在不该给模型读的位置。命中返回原因，否则空串。

    >> 判据必须精确 <<
    第一版用子串匹配（`"/cookies" in path`）→ D:/项目/cookies/x.md 被误杀；
    第二版用「任意路径段相等」→ D:/项目/profiles/ 又被误杀。
    现在是三层：
      1. 秘密目录名（.ssh 这类）—— 出现在哪都拦；
      2. 凭据文件名（id_rsa 这类）—— 精确比名字；
      3. 需要父子组合才成立的（Mozilla/Firefox/Profiles）——
         单看一个词不算数。
    """
    parts = [part.lower() for part in p.parts]
    for d in _READ_DENY_DIRS:
        if d in parts:
            return d
    name = (p.name or "").lower()
    if name in _READ_DENY_FILES:
        return name
    for parent, child in _READ_DENY_PAIRS:
        if child in parts:
            i = parts.index(child)
            if i > 0 and parts[i - 1] == parent:
                return f"{parent}/{child}"
    return ""


class SecurityGate:
    def __init__(self) -> None:
        self.cfg = get_config().security
        self._denylist = [re.compile(p, re.IGNORECASE) for p in self.cfg.command_denylist]
        self._readonly = [re.compile(p, re.IGNORECASE) for p in getattr(self.cfg, "readonly_commands", [])]
        self.mode = effective_mode(self.cfg)
        if self.mode == "full":
            self._confirm_set = set(ALWAYS_CONFIRM)
        elif self.mode == "strict":
            self._confirm_set = closable_actions() | set(ALWAYS_CONFIRM)
        else:
            self._confirm_set = set(self.cfg.confirm_actions) | set(ALWAYS_CONFIRM)
        self._pending: dict[str, PendingAction] = {}
        self._approved: dict[str, PendingAction] = {}
        # 安全闸门会同时被事件循环和后台线程调用；每个会话只能有一条
        # 待确认/已授权状态，读改写必须是一个原子操作，不能让两个任务互相覆盖。
        self._state_lock = threading.RLock()
        self._audit_lock = threading.RLock()
        self.audit: list[dict[str, Any]] = []

    # ------------------------------------------------------ 风险判定

    def classify(self, action: str, params: dict[str, Any] | None = None) -> Risk:
        """判定动作风险等级。

        判定顺序（从严）：
          1. 动作名本身在确认清单里 -> HIGH
          2. 动作名对应的风险类别在确认清单里 -> HIGH
          3. 其余 -> SAFE
        """
        params = params or {}

        # >> 严格档：所有命令一律先问 <<
        # 放在最前，把「只读命令免确认」一并盖掉 —— 这就是 strict 的定义。
        # 黑名单在 screen_command（更早、更硬）拦，不受这里影响。
        if self.mode == "strict" and action in ("cmd.run", "run_command"):
            return Risk.HIGH

        # >> 新建文件不算高危，覆盖才算 <<
        # 2026-10-21：`fs.write` 一上线，连「建一个 test.txt 写 hello」
        # 都要弹二次确认 —— 用户感受到的就是「让它干点什么都干不了」。
        # 判据按**事实**来：目标不存在 = 只是新建（可逆、无破坏）；
        # 目标已存在 = 覆盖旧内容（不可逆），照旧要问。
        if action == "fs.write":
            raw = str(params.get("path") or "")
            try:
                cand = Path(raw).expanduser()
                if not cand.is_absolute():
                    # 相对路径按进程工作目录解析 —— 和真正写盘时一致
                    cand = Path.cwd() / cand
                if not cand.exists():
                    return Risk.SAFE
            except OSError:
                pass

        # 批量写入要看规模，不能一刀切
        if action == "excel.write_cells":
            cells = 0
            for row in params.get("values") or []:
                cells += len(row) if isinstance(row, (list, tuple)) else 1
            if cells < BULK_WRITE_THRESHOLD:
                return Risk.SAFE

        # >> 第 0 档：不可逆命令，谁开权限都要问 <<
        # 必须在「配置清单」**之前**判 —— 否则用户把 run_command
        # 从清单里去掉（或者开完全访问），格式化磁盘就直接跑了。
        # 用户原话：「除非是很高压的，比如说格式化某个磁盘这种。」
        cmd = params.get("command") or params.get("target") or ""
        if cmd and self.is_confirm_command(str(cmd)):
            return Risk.HIGH

        if action in self._confirm_set:
            return Risk.HIGH
        tag = ACTION_RISK_TAGS.get(action)
        if tag and tag in self._confirm_set:
            return Risk.HIGH
        return Risk.SAFE

    def is_readonly_command(self, command: str) -> bool:
        """纯查询命令不需要确认，否则「运行 ipconfig」每次都要点确认太烦。"""
        cmd = str(command or "").strip()
        # 白名单只认命令前缀；拼接、重定向和命令替换会绕过它，必须整体拒绝。
        if not cmd or re.search(r"[&|<>^;\r\n`]|%[^%]+%|![^!]+!|\$\(|\(|\)", cmd):
            return False
        return any(pat.search(cmd) for pat in self._readonly)

    #: >> 用户 2026-10-13 明确要求「必须问」的那一类命令 <<
    #:
    #: 原话：「删除，命令，杀进程，永远可以问，永远不用问，
    #: 除非是很高压的，比如说**格式化某个磁盘**这种。」
    #:
    #: 所以有第三档：**这条命令本身不可逆**，不管「完全访问」开没开，
    #: 不管配置里写没写 run_command，一律先问。
    #:
    #: 为什么单独一档而不靠 run_command：
    # 用户已经明确说了 run_command 那一档别烦他了。
    # 而格式化磁盘、删分区、改引导确实不该不问 ——
    # 那是**物理上找不回来**的操作，跟「删文件」不是一个量级。
    #:
    #: 和 command_denylist 的区别：
    #   denylist → **直接拒绝**（谁都别想跑）
    #   这里    → **允许但先问**（你确定就做）
    #: 比如 diskpart 的 format 是要问的，整个 diskpart 拉黑太粗。
    CONFIRM_COMMANDS: tuple[str, ...] = (
        # 格式化 / 删分区：物理不可逆
        r"\bformat\s+[a-z]:", r"\bformat\s+fs:",
        r"\bclean\s+all\b", r"\bclean\s+[a-z]r?\b",
        r"\bcreate\s+partition\b", r"\bdelete\s+partition\b",
        # 系统引导 / 分区表
        r"\bdiskpart\b", r"\bvssadmin\s+delete\b", r"\bbcdedit\b",
        # 关机重启（会中断正在跑的活）
        # >> 加了 /exe 和参数位，否则「shutdown.py」这种文件名也被拦 <<
        # \\b 只能保证「不是字母」，拦不住「.py」「-s」这些。
        # 误伤日常命令比漏判危险命令更烦人 —— 用户天天见的文件名不该弹框。
        # 裸 shutdown 也要拦 —— 它默认就是 30 秒后关机。
        # 判据拆成两条：「带参数」或「命令到此为止」都算，
        # 只有后面还跟着别的东西（.py / _config 之类）才放过。
        r"\bshutdown(?:\.exe)?(?=\s*$|\s+[/\-])",
        r"\brestart-computer\b", r"\bstop-computer\b",
        r"\brshutdown\b",
        # 改注册表里的关键项
        r"\breg\s+delete\s+HKLM", r"\breg\s+add\s+HKLM",
        # 磁盘工具 / 分区软件
        r"\bdiskpart\b", r"\bformat\.com\b",
    )

    def is_confirm_command(self, command: str) -> bool:
        """这条命令是不是「不可逆到必须问」的那一类。

        返回 True 时**不管配置怎么配都要问** ——
        这是用户明确要求的最后一道。
        """
        # >> 这里必须挡非字符串 <<
        # 第一版直接 `(command or "").strip()`，遇到 MagicMock / 数字 / None
        # 就抛 TypeError。而这条路在命令判定的最前面，
        # 一个类型错误会把整个 classify 带崩 —— 连「要不要问」都答不出来。
        # 命令参数来自界面，属于**不可信输入**。
        if not isinstance(command, str):
            return False
        cmd = command.strip()
        if not cmd:
            return False
        return any(re.search(p, cmd, re.IGNORECASE) for p in self.CONFIRM_COMMANDS)

    def screen_command(self, command: str) -> None:
        """命令行黑名单。命中直接 BlockedError。"""
        #>> 这里也要挡非字符串<<
        # 上面 `is_confirm_command` 已经挡了一道，但那是**另一个函数** ——
        # 「一个地方挡了就到处都挡」是最常见的想当然。
        # `screen_command` 在黑名单判定路径上，命令参数来自界面（不可信输入），
        # 遇到 int / list / MagicMock 会抛 AttributeError，
        # **把整个安全闸门带崩** —— 于是黑名单根本没执行。
        if not isinstance(command, str):
            log.warning("命令不是字符串（%s），按无法校验处理", type(command).__name__)
            raise BlockedError(
                "已拒绝：命令格式不对，没法核对是否安全。\n\n"
                + kv_block([
                    ("收到", f"{type(command).__name__}: {command!r}"[:120]),
                    ("怎么办", "用一句话说清楚要跑什么，比如「看看 git 状态」"),
                ])
                + "\n\n出于安全，这里不做猜测。"
            )
        cmd = command.strip()
        if not cmd:
            raise BlockedError("命令是空的。")

        for pat in self._denylist:
            if pat.search(cmd):
                log.warning("命令被黑名单拦截: %s", cmd)
                raise BlockedError(
                    "已拒绝：这条命令会破坏系统数据\n\n"
                    + kv_block([("命令", cmd), ("规则", pat.pattern)])
                    + "\n\n黑名单不放行，也不提供二次确认。"
                    "如果确实需要执行，请在电脑上手动操作。"
                )

    # ------------------------------------------------------ 档案里的权限

    def check_profile(
        self,
        uid: str,
        action: str,
        params: dict[str, Any] | None = None,
        user_text: str = "",
    ) -> None:
        """执行档案里声明的禁止项。

        这是**用户自己写的规矩**，优先级高于内置黑名单 ——
        内置的只管「会毁系统的」，用户写的管「我不想要你做的」。

        两道判据：
          1. 原话直接命中（用户说「帮我安装软件」）
          2. 命令特征命中（用户说「装个 XX」，实际命令是 winget install）
        """
        try:
            from .preamble import denied_keywords

            keywords = denied_keywords(uid)
        except Exception as exc:  # noqa: BLE001
            # >> 必须 fail-closed<<
            # 原来这里只`log.debug` 然后 return —— 也就是**读不到档案就放行**。
            # 后果：档案里写的「禁止安装软件、修改注册表」**整条失效**，
            # 而且用户看不出任何异常（debug 级日志默认根本不打印）。
            #
            # 这是用户自己给自己加的锁。锁读不出来的时候：
            # 放行 = 门开着，而且用户以为它是锁着的
            #     （比没有锁更危险 —— 他会以为受保护了）。
            # 拒绝 = 用户会看到「读档案失败，这次先拦下来」，他知道要修。
            #
            # 所以：**fail-closed，并且要让他看见。**
            log.error("读档案权限失败，本次动作按拒绝处理：%s", exc, exc_info=True)
            raise BlockedError(
                "已拒绝：读不到你的档案权限设置。\n\n"
                "你定的规矩（禁止项）存在 档案 里，这次没读到，"
                "所以先拦下来 —— 宁可多问一句，不能在你不知情的情况下动。\n\n"
                + kv_block([
                    ("原因", f"{type(exc).__name__}: {exc}"),
                    ("怎么办", "打开控制台的「档案」看一眼，或看 数据/日志/ 里的报错"),
                ])
                + "\n\n确认无误后可以再说一次。"
            )
        if not keywords:
            return

        params = params or {}
        haystack = " ".join(str(x) for x in (
            user_text,
            params.get("command", ""),
            params.get("target", ""),
            params.get("path", ""),
            action,
        ) if x)

        for kw in keywords:
            hit = ""
            if kw in haystack:
                hit = f"提到「{kw}」"
            else:
                for pat in _DENY_SYNONYMS.get(kw, ()):
                    if re.search(pat, haystack, re.IGNORECASE):
                        hit = f"命令特征匹配「{kw}」"
                        break
            if hit:
                log.warning("档案权限拦截：%s -> %s", kw, haystack[:120])
                raise BlockedError(
                    f"已拒绝：你的档案里写了「禁止 {kw}」\n\n"
                    + kv_block([("触发", hit), ("动作", action)])
                    + "\n\n这条规则是你在档案里定的，我不会绕过去。"
                    "要改的话编辑档案的「操作电脑的权限」一节。"
                )

    def _resolve_in(self, target: str, roots_attr: str, what: str) -> Path:
        """把路径解析到绝对形式并确认它在白名单内。"""
        p = Path(target).expanduser()
        if not p.is_absolute():
            p = (ROOT / p).resolve()
        else:
            p = p.resolve()
        roots = [_abs_root(r) for r in getattr(self.cfg, roots_attr)]
        for root in roots:
            try:
                p.relative_to(root)
                return p
            except ValueError:
                continue
        raise BlockedError(
            f"拒绝{what}：`{p}` 不在允许的目录内。\n"
            f"允许范围：{[str(r) for r in roots]}\n"
            "这是硬性安全边界，范围外的位置请自行处理。\n"
            "要改范围就编辑 配置/配置.yaml 里的 security 段。"
        )

    def screen_write_path(self, target: str) -> Path:
        """创建 / 移动 / 重命名的范围检查。

        和 `screen_delete_path` **故意是两套**：
        删除是不可逆的，所以只给工作区；
        建文件夹、挪文件不破坏东西，范围要宽得多，
        否则用户在桌面上建个目录都做不到（2026-10-15 踩过）。
        """
        return self._resolve_in(target, "write_allow_roots", "写入")

    def screen_read_path(self, target: str) -> Path:
        """读内容 / 列目录的范围检查：**黑名单制，不设白名单**。

        >> 三次踩坑才定下这条规则 <<
        1. 最初读路径完全裸奔（MCP 的 read_file 能读整盘私钥）。
        2. 2026-10-20 给它套上 `screen_write_path` ——
           `C:\\Windows`、`C:\\Program Files` 全被拒，
           「识别一个东西是不是软件」当场报废。
        3. 改成「写入白名单 + 额外可读根」，`D:\\项目\\x.txt` 又读不了 ——
           用户装软件、放资料根本不一定在 C 盘。

        **结论：读文件是用户的核心诉求，白名单一定会误杀正常需求，
        表现为「能力看着在、实际用不了」——这比不设防更让人绝望。**
        所以读只挡真正的红线：私钥、云凭据、浏览器密码库。
        挡的是「被诱导后能造成不可挽回泄露」的那一小撮，
        不是「用户可能想读的」绝大多数。

        写/删/移仍然走白名单（那几类会破坏东西，性质不同）。
        """
        p = Path(target).expanduser()
        p = (ROOT / p).resolve() if not p.is_absolute() else p.resolve()
        deny = read_denied(p)
        if deny:
            raise BlockedError(
                f"拒绝读取：`{p}` 落在受保护位置（{deny}）。\n"
                "私钥、凭据、浏览器密码库不交给模型读，这是硬边界。")
        return p

    def screen_stat_path(self, target: str) -> Path:
        """只查「存不存在 / 是文件还是目录 / 多大」，不读内容。

        和 `screen_read_path` 同一套黑名单：判断一个东西是什么
        不该因为它在 D 盘就答不了，但也不许去点密钥。
        """
        return self.screen_read_path(target)

    def screen_move_path(self, target: str) -> Path:
        """移动 / 重命名的源和目标都走同一套检查。"""
        return self._resolve_in(target, "write_allow_roots", "移动")

    def screen_delete_path(self, target: str) -> Path:
        """删除类操作只允许在工作区白名单内。"""
        p = Path(target).expanduser()
        if not p.is_absolute():
            p = (ROOT / p).resolve()
        else:
            p = p.resolve()

        allowed_roots = [(ROOT / r).resolve() for r in self.cfg.delete_allow_roots]
        for root in allowed_roots:
            try:
                p.relative_to(root)
                return p
            except ValueError:
                continue
        raise BlockedError(
            f"拒绝删除：`{p}` 不在允许删除的目录内。\n"
            f"允许范围：{[str(r) for r in allowed_roots]}\n"
            "这是硬性安全边界，工作区外的文件请自行处理。"
        )

    def authorize_coding(self, uid: str, action: str, params: dict[str, Any],
                         user_text: str = "", *, session_key: str = "",
                         operation_id: str = "", employee_id: str = "") -> None:
        """精确动作、参数、会话和引擎绑定的一次性授权，始终重做硬边界检查。"""
        self.check_profile(uid, action, params, user_text)
        if action == "cmd.run":
            self.screen_command(str(params.get("command", "")))
        if action == "fs.delete":
            self.screen_delete_path(str(params.get("path", "")))
        if action == "fs.patch":
            from .coding.history import is_sensitive_path
            files = params.get("files")
            if not isinstance(files, list) or not files:
                raise BlockedError("拒绝补丁：缺少逐文件授权信息")
            seen: set[str] = set()
            for item in files:
                if not isinstance(item, dict):
                    raise BlockedError("拒绝补丁：文件授权信息格式错误")
                path = item.get("path")
                operation = item.get("operation")
                if (not isinstance(path, str) or not path or not Path(path).is_absolute()
                        or operation not in {"add", "update", "delete"}):
                    raise BlockedError("拒绝补丁：路径或子操作无效")
                key = str(Path(path).resolve()).casefold()
                if key in seen:
                    raise BlockedError("拒绝补丁：重复/别名/大小写路径")
                seen.add(key)
                if is_sensitive_path(path):
                    raise BlockedError("拒绝补丁：包含密钥/配置/凭据敏感路径")
                for name in ("current_sha256", "new_sha256"):
                    digest = item.get(name)
                    if name not in item or (digest is not None and
                            (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest))):
                        raise BlockedError("拒绝补丁：缺少或无效的完整 SHA256")
                if ((operation == "add" and (item["current_sha256"] is not None or item["new_sha256"] is None))
                        or (operation == "update" and (item["current_sha256"] is None or item["new_sha256"] is None))
                        or (operation == "delete" and (item["current_sha256"] is None or item["new_sha256"] is not None))):
                    raise BlockedError("拒绝补丁：子操作与存在性哈希不一致")
                subaction, label = {"add": ("fs.create", "新增文件"),
                                    "update": ("fs.overwrite", "覆盖文件"),
                                    "delete": ("fs.delete", "删除文件")}[operation]
                self.check_profile(uid, subaction, {**item, "target": label}, user_text)
                if operation == "delete":
                    self.screen_delete_path(path)
        risk = self.classify(action, params)
        if risk not in (Risk.HIGH, Risk.BLOCKED):
            return
        if not session_key:
            reason = (f"已拒绝：{action} 需要二次确认，但调用没有绑定会话；"
                      "本次未执行、未挂起。")
            self.audit_append(action, params, "blocked", reason)
            raise BlockedError(reason)
        with self._state_lock:
            approved = self._approved.pop(session_key, None)
        if approved is not None:
            if (approved.expired or approved.action != action
                    or approved.params != params or approved.operation_id != operation_id
                    or str(approved.employee_id or "") != str(employee_id or "")):
                raise BlockedError("确认无效：操作、参数、任务或有效期已变化，请重新发起。")
            self.audit_append(action, params, "confirmed")
            return
        reason = (f"需要确认：{action}；"
                  "请由上层以当前会话挂起精确操作，确认后再执行。")
        self.audit_append(action, params, "needs-confirm", reason)
        raise NeedConfirmError(
            self.require_confirm(
                session_key, action, params,
                f"代码模式准备执行 {action}，确认后才会继续。",
                mode="coding", operation_id=operation_id,
                employee_id=employee_id,
            )
        )

    # ------------------------------------------------------ 二次确认

    def require_confirm(
        self,
        session_key: str,
        action: str,
        params: dict[str, Any],
        description: str,
        *,
        mode: str = "system",
        operation_id: str = "",
        employee_id: str = "",
    ) -> PendingAction:
        """挂起一个高危动作并返回待确认对象。调用方负责把 prompt() 回给用户。

        一个会话同一时刻只能有一份待确认快照。并发调用不能静默覆盖
        旧动作，否则用户确认的可能不是屏幕上看到的那一条。
        """
        clean_employee = str(employee_id or "").strip()
        snapshot = copy.deepcopy(params)
        pending = PendingAction(
            session_key=session_key,
            action=action,
            params=snapshot,
            risk=Risk.HIGH,
            description=description,
            mode=mode,
            operation_id=operation_id,
            employee_id=clean_employee,
            ttl=self.cfg.confirm_ttl,
        )
        with self._state_lock:
            existing = self._pending.get(session_key)
            if existing is not None and existing.expired:
                self._pending.pop(session_key, None)
                existing = None
            approved = self._approved.get(session_key)
            if existing is not None or approved is not None:
                current = existing or approved
                assert current is not None
                same = (
                    current.action == action
                    and current.params == snapshot
                    and current.operation_id == operation_id
                    and str(current.employee_id or "") == clean_employee
                )
                if same and existing is not None:
                    return existing
                raise BlockedError(
                    "当前会话已有未完成的确认操作，不能并发挂起另一条高危操作。"
                    "请先确认、取消或等待原操作过期。"
                )
            self._pending[session_key] = pending
        self.audit_append(action, params, "pending", description)
        log.info("高危动作挂起待确认 session=%s action=%s", session_key, action)
        return pending

    def peek_pending(self, session_key: str) -> PendingAction | None:
        with self._state_lock:
            p = self._pending.get(session_key)
            if p and not p.expired:
                return p
            if p:
                log.info("确认超时作废 session=%s action=%s", session_key, p.action)
                self._pending.pop(session_key, None)
            return None

    def take_expired(self, session_key: str) -> PendingAction | None:
        """原子取走已过期的待确认动作，供上层清理对应执行器。"""
        with self._state_lock:
            pending = self._pending.get(session_key)
            if pending is None or not pending.expired:
                return None
            return self._pending.pop(session_key, None)

    def audit_snapshot(self, limit: int = 0) -> list[dict[str, Any]]:
        """在线程安全地复制审计记录，避免调用方遍历时与追加竞争。"""
        with self._audit_lock:
            rows = list(self.audit)
        return rows[-limit:] if limit and len(rows) > limit else rows

    def resolve(self, text: str) -> str:
        """把用户回复解析为 confirm / cancel / unknown。"""
        t = text.strip().lower().replace("　", "")
        if not t:
            return "unknown"
        if t in CONFIRM_WORDS or any(t.startswith(w) for w in ("确认", "确定执行")):
            return "confirm"
        if t in CANCEL_WORDS:
            return "cancel"
        return "unknown"

    def take(self, session_key: str) -> PendingAction | None:
        with self._state_lock:
            return self._pending.pop(session_key, None)

    def confirm_pending(self, session_key: str, action: str, params: dict[str, Any], *, operation_id: str = "", employee_id: str = "") -> bool:
        """仅确认当前挂起的同一动作、参数、会话和员工身份。"""
        with self._state_lock:
            pending = self._pending.get(session_key)
            if pending is None or pending.expired:
                self._pending.pop(session_key, None)
                return False
            if pending.action != action:
                return False
            if (pending.params != params or pending.operation_id != operation_id
                    or str(pending.employee_id or "") != str(employee_id or "")):
                return False
            self._pending.pop(session_key, None)
            self._approved[session_key] = pending
        self.audit_append(action, params, "confirmed")
        return True

    def clear_coding(self, session_key: str, operation_id: str = "") -> None:
        """取消、完成或超时后移除该任务的挂起动作及未消费授权。"""
        with self._state_lock:
            for store in (self._pending, self._approved):
                pending = store.get(session_key)
                if (pending is not None and pending.mode == "coding"
                        and (not operation_id or pending.operation_id == operation_id)):
                    store.pop(session_key, None)

    def clear_session(self, session_key: str) -> None:
        """身份切换时清理该会话的全部确认状态。"""
        with self._state_lock:
            self._pending.pop(session_key, None)
            self._approved.pop(session_key, None)

    # ------------------------------------------------------ 审计

    def audit_append(self, action: str, params: dict, status: str, note: str = "") -> None:
        # >> 落盘 <<
        # 原来只记在内存里，进程一重启就没了。
        # 而「你上周到底用了哪些功能」这个问题**跨会话**才答得出来 ——
        # 权限建议就靠它。单独一个文件存，别混进审计列表。
        try:
            from .permcheck import record_use

            record_use(action, params, status)
        except Exception:  # noqa: BLE001 - 记录失败不能影响主流程
            pass
        with self._audit_lock:
            self.audit.append(
                {
                    "ts": time.time(),
                    "action": action,
                    "params": {k: str(v)[:200] for k, v in params.items()},
                    "status": status,
                    "note": note,
                }
            )
            if len(self.audit) > 2000:
                del self.audit[:1000]


_gate: SecurityGate | None = None


def get_gate() -> SecurityGate:
    global _gate
    if _gate is None:
        _gate = SecurityGate()
    return _gate


def reset_gate() -> None:
    """配置改了权限档后重建闸门，让新档位立刻生效。

    重建会丢弃挂起中的待确认动作 —— 换权限时旧确认作废，
    这是安全的方向（避免「切到完全访问后，之前挂的高危动作被顺手确认」）。
    """
    global _gate
    _gate = None
