"""插件（Plugin）—— 对外的**唯一**扩展单元。

为什么要有这一层
----------------
改造前这个项目里有**三套并行的扩展机制**，各自一套加载、各自一套显示：

  1. 技能   ``技能/*/SKILL.md``  + 可选 ``skill.py``   —— 21 个
  2. MCP    ``配置.yaml`` 里的 ``mcp.servers``           —— 外部 server
  3. 模式   ``wda/modes/*`` + ``Mode`` 枚举              —— 内置能力

对使用者来说这是三件不同的事：三种装法、三种开关、三处找文档。
「万物皆插件」要解决的就是这个 —— **对外只有一个协议**。

但要说清一件事：**这层是聚合，不是重写。**
- 技能仍由 :mod:`wda.skills` 加载执行（代码审计直接复用 ``audit_code``）
- MCP 仍由 :mod:`wda.mcp` 连接（那个 client 自己写的，不要重造）
- 模式仍是内置能力（``Mode`` 枚举和路由层**故意不动** ——
  那 73 处硬编码里藏着「改错一处就是有时候问不出话」的坑，见 ``文档/11-插件化改造.md``）

所以这一层做的是：**把三样东西用同一个数据结构描述出来**，
让「装了什么 / 开了哪些 / 要什么权限」有一个统一答案。
模式作为 ``builtin=True`` 的插件对外呈现，第三方不能装也不能卸载 ——
这样对外是「一个插件生态」，而内核该稳的地方一点没动。

三种 kind
----------
============  ==========================================================
kind          说明
============  ==========================================================
``prompt``    只有指令正文，装上即改模型的行为
``code``      带可执行代码（``skill.py``），安装前过静态审计
``mcp``       外部 MCP server，工具在运行时连过来
============  ==========================================================

安全上有一点要讲明白：**这里没有沙箱。**
``code`` 类插件的静态审计挡的是「明显的恶意」，不是「有漏洞的代码」——
Python 里绕过静态检查的办法多得是（:mod:`wda.skills` 自己的 docstring 也这么写）。
真正的防线是：装之前让人看见它想干什么，以及别乱装。
这是「任何本地插件系统都绕不开的事实」，假装有沙箱比没有更危险。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .logging_setup import get_logger

log = get_logger("plugins")


class PluginKind(str, Enum):
    """插件的三种形态。值即对外文档里写的字符串。"""

    PROMPT = "prompt"
    CODE = "code"
    MCP = "mcp"

    @property
    def label(self) -> str:
        return {
            PluginKind.PROMPT: "指令插件",
            PluginKind.CODE: "代码插件",
            PluginKind.MCP: "MCP 插件",
        }[self]


#: 插件能声明的权限。**声明不等于自动获得**——
#: 真要执行时还得过 :mod:`wda.security` 那道闸门。
#:
#: 存在的意义是「装之前能看见它要什么」，不是「装了就一定给」。
PERMISSIONS = ("fs.read", "fs.write", "net", "shell", "screen", "process")


@dataclass
class Plugin:
    """一个插件。**三种机制共用这一个结构。**"""

    id: str
    name: str
    kind: PluginKind
    description: str = ""
    version: str = "1.0.0"
    author: str = ""
    #: 触发词（prompt/code 用；mcp 插件靠工具名被模型选）
    triggers: list[str] = field(default_factory=list)
    #: 这个插件要哪些权限（只是声明，见上面的注释）
    permissions: list[str] = field(default_factory=list)
    #: 是否随项目发货（内置技能、内置能力都是 True）
    #:
    #: >> 它**不等于**「不可卸载」<<
    #: 项目里 19 个内置技能全写了 ``builtin: true``，
    #: 所以这个字段**没有区分力** —— 它只说明「我自带的」，
    #: 说明不了「不许关」。
    #:
    #: 之前我在插件层直接拿它当「不可卸载」用，结果是
    #: **19 个技能全都不给关**，用户想禁用某个技能也做不到。
    #: 两件事必须分开：**来源**是这个字段，能不能关看下面两个。
    builtin: bool = False
    #: 可否被用户关掉。内置能力（代码/聊天/办公）不可关 ——
    #: 关掉之后主流程没有落点（「处理这个表」该走哪？）。
    #: 内置**技能**可以关 —— 它们是可选能力，不是主流程。
    #: 第三方一律可关。
    user_disableable: bool = True
    #: 默认是否启用。
    #:
    #: 默认 True 的只有内置插件（代码/聊天/办公）——
    #: 用户说过「内置功能不许要求用户会写配置」，
    #: 装好就该能用，问一句「要不要装」是把自己的活推给用户。
    #: 第三方插件默认 False：来源未知的东西不该自动获得执行权。
    default_on: bool = False
    #: 是否已启用（用户可改）
    on: bool = True
    #: 打包路径 / skill.py 路径 / MCP 配置，看 kind 而定
    path: Path | None = None
    #: 引用源（skill id / MCP server 名 / mode 名）——
    #: **不复制行为，只记在哪**。真正的加载还是走原来那三套。
    ref: str = ""
    #: 加载或审计时发现的问题 —— **硬拦级**（真装不了的那种）
    issues: list[str] = field(default_factory=list)
    #: 审计的**提醒**（装之前让人看见，不阻止）
    #:
    #: >> 为什么必须分开<<
    #: `skills.py` 里 `audit_code()`（硬拦）和 `warn_code()`（提醒）是两个函数，
    #: 因为两者性质完全不同。刚写这一层时我只取了 `issues`，
    #: 结果 19 个技能里 18 个标红 —— 因为「导入了 os」这种**几乎每个技能都有**
    #: 和「动态执行代码」这种该拦的混在了一起。
    #:
    #: **全标红等于没标。** 就像高危标记亮一片之后，
    #: 用户就不看了（项目里「硬编码白名单会漏」是同一个道理）。
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind.value,
            "kind_label": self.kind.label,
            "description": self.description,
            "version": self.version,
            "author": self.author,
            "triggers": list(self.triggers),
            "permissions": list(self.permissions),
            "builtin": self.builtin,
            "user_disableable": self.user_disableable,
            "default_on": self.default_on,
            "on": self.on,
            "ref": self.ref,
            "issues": list(self.issues),
            "warnings": list(self.warnings),
        }

    @property
    def risky(self) -> bool:
        """装它要不要留个心。界面上高亮。

        >> 只看硬拦和危险权限，不看普通提醒<<
        如果把「导入了 os」也算进来，那几乎所有插件都是 risky，
        标记就失效了 —— **一个永远亮着的警示等于没有警示。**
        """
        return bool(self.issues) or bool(
            {"fs.write", "shell", "process", "screen"} & set(self.permissions)
        )


# ---------------------------------------------------------------- 内置能力
#: 三个内置能力。它们是**模式**，但对外说自己是插件。
#:
#: 这条映射是「对外统一」的全部含义：文档、界面、安装器里它们和其他插件一样，
#: 而内核里它们仍然是 ``Mode`` 枚举驱动的静态分支。
#: **故意不做的事**：不改路由、不动那73 处硬编码。
#: 理由写在 ``文档/11-插件化改造.md``，一句话版本是——
#: 那是这个项目最容易出静默失效的地方，插件化不构成重写它的理由。
BUILTIN_MODES = (
    ("coding", "代码", "读懂整个仓库 → 改 → 跑验证 → 不通过接着改",
     ("fs.read", "fs.write", "shell", "process")),
    ("chat", "聊天", "普通对话、问答、用本地能力和 MCP 工具",
     ("fs.read", "net")),
    ("office", "办公", "Excel / PPT / Word 的读写、生成、分析、转换",
     ("fs.read", "fs.write")),
)


def builtin_plugins() -> list[Plugin]:
    """三个内置能力，以插件形态返回。

    ``default_on=True`` —— 用户要求「点开就是开」，
    不该在首次运行时问「要不要装办公模式」。
    """
    return [
        Plugin(
            id=f"builtin.{mode}",
            name=name,
            kind=PluginKind.PROMPT,
            description=desc,
            version="1.0.0",
            author="built-in",
            permissions=list(perms),
            builtin=True,
            # >> 三个内置能力不可关<<
            # 它们是主流程：关掉「办公」之后，用户发一句
            # 「处理这个表」就没有落点了 —— 没有明确的降级路径之前，
            # 给一个关了之后行为不明的开关，比不给更糟。
            # （项目里有过的教训：MCP 那个「关闭」按钮长得不像删除，
            #   点完就再也开不回来。见 ``wda/mcp.py`` 的 configured/active。）
            user_disableable=False,
            default_on=True,
            on=True,
            ref=mode,
        )
        for mode, name, desc, perms in BUILTIN_MODES
    ]


__all__ = ["BUILTIN_MODES", "PERMISSIONS", "Plugin", "PluginKind",
           "builtin_plugins"]
