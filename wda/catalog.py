"""能力清单 —— 这个东西到底会做什么。

为什么要单独列一份
----------------
用户的原话：「他调动工具的能力很强，他内置的工具是哪些，列出来了吗？我知道吗？」

**不知道 = 不会用。** 一个 Agent 的能力如果只存在于代码里，用户就只能
靠猜来使用它 —— 他永远只会用最熟悉的那几个，剩下 80% 白写。

所以这份清单要满足三件事：
  1. **能列全** —— 从各个模块的 ACTIONS 表和工具表里自动汇总，
     不是手写的（手写的必然和代码脱节）
  2. **说人话** —— 列的是「你能让它做什么」，不是「函数叫什么」
  3. **能自查** —— 自检里对着它核对，漏登记会被发现
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .logging_setup import get_logger

log = get_logger("catalog")


@dataclass
class Item:
    name: str
    desc: str
    #: 怎么用（给用户的示例说法）
    say: str = ""
    #: 有没有副作用（要二次确认的那种）
    risky: bool = False

    def to_dict(self) -> dict:
        return {"name": self.name, "desc": self.desc, "say": self.say, "risky": self.risky}


@dataclass
class Group:
    key: str
    title: str
    note: str = ""
    items: list[Item] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "key": self.key, "title": self.title, "note": self.note,
            "count": len(self.items),
            "items": [i.to_dict() for i in self.items],
        }


#: 系统动作 -> 说人话的说明。
#:
#: >> 这里原来写的是**函数名**，而 ACTIONS 的键是**动作名**<<
#: 注释还写着「和 desktop_ops.ACTIONS 一一对应」，但实际：
#:
#:   ACTIONS 的键：fs.delete / fs.list / sys.info …
#:   这里原来写的：delete_path / list_dir / system_info …
#:
#: 结果：`for key in ACTIONS` 拿到 `fs.delete`，
#: `_SYS_DESC.get("fs.delete")` 查不到 → **23 个动作里 16 个
#: 在「帮助」里没有中文说明**，用户看到的是一串英文动作名。
#: `risky=key in ("run_command","delete_path")` 同样永远为假 ——
#: 高危标记一个都没亮。
#:
#: **症状极隐蔽**：不报错、测试全绿，只有用户打开「帮助」才看到。
#: 这正是用户说的「有数百种这种 bug」。
#:
#: 现在键名与 ACTIONS **逐字一致**。
_SYS_DESC: dict[str, tuple[str, str]] = {
    "app.open": ("打开一个程序或文件", "打开记事本"),
    "app.close": ("关掉一个正在运行的程序", "关掉 chrome"),
    "fs.list": ("看某个目录里有什么", "看看桌面上有什么"),
    "fs.read": ("读一个文本文件的内容", "读一下 notes.txt"),
    "fs.find": ("按名字找文件", "找一下所有 xlsx"),
    "fs.delete": ("删掉文件或目录（进回收站，能恢复）", "删掉那个临时文件"),
    "fs.mkdir": ("新建文件夹", "在桌面建一个文件夹"),
    "fs.write": ("写文本文件", "在桌面建个 test.txt，里面写 hello"),
    "fs.move": ("移动或重命名文件", "把这个文件改名叫 xxx"),
    "recycle.list": ("看回收站里有什么", "回收站里有啥"),
    "recycle.restore": ("把回收站里的东西恢复回来", "把刚才删的恢复"),
    "screenshot": ("截屏并回传图片", "截个屏"),
    "sys.info": ("看 CPU / 内存 / 磁盘 / 电池", "电脑状态"),
    "proc.list": ("看哪些程序在吃 CPU 和内存", "看进程"),
    "cmd.run": ("执行一条命令行", "运行 ipconfig"),
    "gui.windows": ("列出当前打开的窗口", "现在开着哪些程序"),
    "gui.focus": ("把某个窗口切到前台", "把记事本切过来"),
    "gui.controls": ("看某个窗口里有哪些能点的东西", "这个窗口里有什么能点"),
    "gui.click": ("按名字点击某个控件", "点那个保存按钮"),
    "gui.type": ("往当前窗口输入文字", "帮我输入这段话"),
    "gui.key": ("按键（回车 / 复制 / 切换窗口…）", "按一下回车"),
    "gui.click_at": ("按坐标点击（兜底，容易点错）", "点屏幕右上角那个"),
    "gui.scroll": ("滚动屏幕", "往下翻两页"),
    "gui.drag": ("拖拽到某个位置", "把这个拖到左边"),
}

#: 有副作用、需要留神的动作。**键名必须与 ACTIONS 一致**，
#: 否则高危标记永远不会亮（原来就是这么失效的）。
_SYS_RISKY: frozenset[str] = frozenset({
    "app.close", "fs.delete", "cmd.run",
    # 下面这些是「能改变别人电脑上的一切」的一组（2026-10-13）
    "gui.type", "gui.key", "gui.click", "gui.click_at", "gui.drag",
    "gui.scroll", "gui.focus",
})

_OFFICE_DESC: dict[str, str] = {
    "inspect": "看表结构：几个工作表、多少行列、表头是什么",
    "preview": "看前几行数据",
    "count": "精确统计有多少行",
    "create": "新建一个工作簿",
    "transform": "读全表 → 变换 → 重新写出",
    "dedupe": "按指定列去重",
    "sort": "按某列排序",
    "filter": "按条件筛选行",
    "dropna": "删掉空值行",
    "strip_text": "清掉单元格两端的空白",
    "rename_cols": "重命名列",
    "write_cells": "往指定单元格写值",
    "set_formula": "给单元格设公式",
    "merge_sheets": "把多个工作表合成一个表",
    "merge_files": "把多个文件合成一个文件",
    "pivot": "做数据透视（分组汇总）",
    "stats": "算数值列的统计量",
    "add_chart": "插入图表",
}

_PPT_DESC: dict[str, str] = {
    "inspect": "看幻灯片结构：几页、每页标题和要点",
    "create": "按大纲生成演示文稿",
    "add_slide": "加一页",
    "replace_text": "替换文字",
    "set_font": "改字体字号",
    "set_theme": "套一个配色主题",
    "export_pdf": "导出成 PDF",
}

#: 代码工具。**这是第一能力**，放在最前面。
_CODE_TOOLS: list[tuple[str, str, str]] = [
    ("list_files", "看目录里有什么（带文件大小）", "看看 src 里有什么"),
    ("read_file", "按行号读文件内容（可指定行范围）", "读一下 wda/app.py"),
    ("grep", "按内容搜代码（比猜文件名靠谱）", "搜一下 def handle_"),
    ("find_files", "按文件名模式找", "找一下所有 .py"),
    ("edit_file", "**精确替换**：给原文片段和新片段，它只改那一处", ""),
    ("write_file", "新建或整文件重写", ""),
    ("delete_file", "删掉一个文件", ""),
    ("run", "跑命令：测试、编译、git 都行", "跑一下 pytest"),
    ("done", "宣布做完（**必须先验证过**）", ""),
]

#: 服务指令（任务 / 空间 / 档案 / 微信 / 定时 / 资料库 / 上下文）
_SERVICE: list[tuple[str, str, str]] = [
    ("任务 / 新建任务 周五前交周报 / 完成 3", "待办清单", "新建任务 交周报"),
    ("空间 / 新建空间 网站改版 / 切换空间 X", "把不同项目的文件隔开", "新建空间 网站改版"),
    ("档案 / 记下 启动方式别用 .bat / 档案", "手写的硬性规矩，每次干活前都读一遍", "记下 权限 禁止安装软件"),
    ("微信", "看微信怎么接、现在接上没有", "微信"),
    ("定时任务 / 新建定时任务 每天 9:00 xxx", "到点自动跑，结果发回这个会话", "新建定时任务 每天 9:00 汇总昨天的文件"),
    ("资料库", "跨空间看全部文件", "资料库"),
    ("技能 / 安装技能 X / 卸载技能 X", "装第三方能力，装前做安全审计", "技能"),
    ("上下文 / 清理工具输出 / 压缩", "看用量明细、分类清理", "上下文"),
    ("记忆 / 模型 / 状态 / 自检 / 审计 / 帮助", "杂项", "帮助"),
]


def build() -> list[Group]:
    """汇总出一份完整清单。**全部从代码里读，不手写。**"""
    groups: list[Group] = []

    # ---- 代码能力（第一能力，放最前）
    g = Group("coding", "代码能力（第一能力）",
              "看代码 → 改 → **跑验证** → 不通过接着改。默认最高强度："
              "3 个候选方案选优 + 独立评审。")
    for name, desc, say in _CODE_TOOLS:
        g.items.append(Item(name, desc, say))
    groups.append(g)

    # ---- 系统控制
    try:
        from .modes.system import desktop_ops

        g = Group("system", "系统控制", "有副作用的操作会先问你一句。")
        for key in desktop_ops.ACTIONS:
            desc, say = _SYS_DESC.get(key, (key, ""))
            # >> 查不到就用动作自带的说明，别显示英文动作名<<
            # ACTIONS 的值就是 (函数, 说明)，那个说明是**现成的**。
            # 查不到说明时直接用它，而不是把 `fs.delete` 这种丢给用户 ——
            # 至少那句「删除文件（移到回收站，可恢复）」人能看懂。
            if desc == key:
                _fn, auto = desktop_ops.ACTIONS[key]
                if auto:
                    desc = auto
            g.items.append(Item(key, desc, say, risky=key in _SYS_RISKY))
        groups.append(g)
    except Exception as exc:  # noqa: BLE001
        log.warning("读系统动作表失败：%s", exc)

    # ---- 办公
    try:
        from .modes.office import excel_ops, ppt_ops

        g = Group("excel", "Excel 处理", "文件处理全在后台，不碰界面，所以很快。")
        for key in excel_ops.ACTIONS:
            g.items.append(Item(key, _OFFICE_DESC.get(key, key)))
        groups.append(g)

        g = Group("ppt", "PPT 处理")
        for key in ppt_ops.ACTIONS:
            g.items.append(Item(key, _PPT_DESC.get(key, key)))
        groups.append(g)
    except Exception as exc:  # noqa: BLE001
        log.warning("读办公动作表失败：%s", exc)

    # ---- 公开调研与本地资料
    try:
        from .toolkit import _LOCAL_SPECS

        research_items = [
            (name, desc, say)
            for name, desc, _detail, _props in _LOCAL_SPECS
            if name.startswith("research.") or name == "knowledge.search"
            for say in [{
                "research.search_papers": "帮我检索 arXiv 论文：注意力机制",
                "research.fetch_page": "帮我读取这篇公开网页的正文：https://example.com",
                "knowledge.search": "在当前空间资料库里查：项目验收记录",
            }.get(name, "")]
        ]
        if research_items:
            g = Group("research", "调研与资料", "公开网络只读检索，资料库检索绑定当前空间。")
            for name, desc, say in research_items:
                g.items.append(Item(name, desc, say))
            groups.append(g)
    except Exception as exc:  # noqa: BLE001
        log.warning("读科研工具表失败：%s", exc)

    # ---- 服务指令
    g = Group("service", "指令（聊天里直接发）", "不用记格式，换种说法也行。")
    for name, desc, say in _SERVICE:
        g.items.append(Item(name, desc, say))
    groups.append(g)

    # ---- 已装技能
    try:
        from .skills import get_skills

        sk = get_skills()
        if sk.count():
            g = Group("skills", "已安装的技能", "第三方能力，来自 技能/ 目录。")
            for s in sk.list():
                g.items.append(Item(
                    s.title,
                    s.description or (s.kind + " v" + s.version),
                    "、".join(s.triggers[:2]),
                ))
            groups.append(g)
    except Exception as exc:  # noqa: BLE001
        log.debug("读技能表失败：%s", exc)

    return groups


def render(*, brief: bool = False) -> str:
    """给聊天里用的文本。走 textfmt 的排版习惯。

    ``brief`` 只列分组和数量 —— 微信里贴一整份清单太长。
    """
    groups = build()
    total = sum(len(g.items) for g in groups)

    lines = [f"能力清单    {total} 项，分 {len(groups)} 类", ""]

    for g in groups:
        lines.append(f"  {g.title}    {len(g.items)} 项")
        if g.note:
            lines.append(f"    {g.note}")
        if not brief:
            for it in g.items:
                mark = "  " if not it.risky else "! "
                lines.append(f"    {mark}{it.name}")
                lines.append(f"        {it.desc}")
                if it.say:
                    lines.append(f"        说「{it.say}」")
        lines.append("")

    if brief:
        lines.append("  说「工具 全部」看完整清单")
    else:
        lines.append("  带 ! 的是有副作用的，执行前会先问你一句。")
        lines.append("  这些能力在微信和控制台里都能用，是同一套。")
    return "\n".join(lines)


def summary() -> str:
    groups = build()
    parts = [f"{g.title} {len(g.items)}" for g in groups]
    return f"{sum(len(g.items) for g in groups)} 项 · " + " · ".join(parts)


__all__ = ["Group", "Item", "build", "render", "summary"]
