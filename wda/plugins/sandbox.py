"""沙箱插件 —— 边界策略也是可换的。

先说清这个项目里「沙箱」是什么
--------------------------------
2026-10-14 实测的结论（别重新推导）：

- **MCP 没有特殊权限**。``mcp.py`` 用 ``stdio_client`` 起子进程，
  权限和你双击 exe 完全一样。「像 MCP 一样的最高权限」是个假前提。
- **Windows 独立桌面不是解法**。``CreateDesktopW`` 能建，
  但 ``SwitchDesktop`` 会切换用户眼前的整个画面 —— 正好和「不操控主屏幕」相反。
- **真正的机制是会话隔离**。Agent 跑在 Session 1，和用户桌面同会话，
  所以它天生能操控屏幕。这是根本原因，不是缺一个沙盒。
- **用户真正要的**是「别动我的屏幕，但活照干」。

所以这个插件提供的**不是真沙箱**，而是**边界策略**：
它只决定「哪些能力默认不提供」。
「哪些要先问」是另一件事，归 ``security.py`` 那道闸门，两边各管一段。
名字叫 ``sandbox`` 是为了对齐插槽表，不是承诺隔离。

三个实现
--------
:class:`NoSandboxPlugin`   什么都不挡（默认，因为主流程需要能用）
:class:`ScreenOffPlugin`   摘掉屏幕相关能力 —— 「别动我的屏幕」
:class:`ReadOnlyPlugin`    只读模式 —— 演示、试用、看别人的项目时

>> 这份名单**在哪一步生效**（2026-11-22 补上，之前它哪儿都不生效）<<
写出来时 ``filter_tools`` 没有任何调用点，配置里选「只读」等于什么都没发生
—— 用户以为演示机上不能改文件，其实全能改。这正是「空壳」里最坏的一种：
**它假装是一道安全边界**。
现在接在 :func:`wda.toolkit.build_toolbox`：每次拼工具箱时把清单过一遍，
被挡的能力模型根本看不见；派发那一层再兜一次（``ToolBox.allows``）。

名单里同时写**两套拼法**：工具名（``write_file``、``image.generate``）
和动作名（``fs.write``）。因为这套策略要盖住两条链路 ——
模型直接调工具走前者，数字员工的规划/技能走后者。
只写一套就是「看着挡了，其实挡的是另一个名字」。
"""

from __future__ import annotations

from typing import Any

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.sandbox")


class SandboxPlugin(Plugin):
    """边界策略基类。

    **它不做隔离，只做「默认动作范围」。** 真正的拦截在 ``policy`` 插槽
    （``security.py``）里 —— 两者职责不同：
    这里管「哪些能力默认不提供」，那里管「每个动作要不要确认」。
    """

    slot = "sandbox"
    name = "边界"
    version = "1.0.0"
    description = ""

    #: 这个策略下**不提供**的能力前缀。模型清单里就不会出现它们。
    #: 拼法见模块开头那段（工具名 + 动作名两套都要写）。
    blocked: tuple[str, ...] = ()

    #: 「要不要先问一句」**不在这里**——那是 ``security.py`` 的
    #: ``ACTION_RISK_TAGS`` 一家决定的。这里以前另有一份 ``confirm`` 名单，
    #: 但没有任何调用点读它：两份真相里那份没人读的，只会误导读代码的人
    #: （2026-11-22 删掉）。

    def allows(self, tool_name: str) -> bool:
        return not tool_name.startswith(self.blocked) if self.blocked else True

    def filter_tools(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """把不允许的工具**从清单里去掉**。

        >> 为什么是「去掉」而不是「调用时报错」<<
        模型看得见的清单 = 它会考虑的能力。
        让一个能力出现在清单里、然后每次调用被拒，
        模型会反复重试、反复困惑，还会说「我做不到」——
        而实际上它从没被真正允许过。
        **不给它看见，它就不会试。**
        """
        if not self.blocked:
            return tools
        return [t for t in tools if self.allows(_tool_name(t))]

    def note(self) -> str:
        """给用户的一句话说明。**界面上要显示** ——
        被限制了却不说，用户会以为功能坏了。"""
        return ""


def _tool_name(item: Any) -> str:
    """从两种写法里取工具名。

    工具清单有两种形状：扁平的 ``{"name": ...}``（插件自己报的那份、
    MCP 的清单），和 function calling 的
    ``{"type": "function", "function": {"name": ...}}``（发给模型的 schema）。
    只认一种会发生什么？名字取成空字符串，而空字符串**不以任何前缀开头** ——
    于是「过滤」跑了、一个工具都没挡下来，这道墙看着还在其实不存在。
    这类「写了但静默无效」是本项目最贵的一类缺陷，所以两种都得认。
    """
    if isinstance(item, dict):
        inner = item.get("function")
        if isinstance(inner, dict) and inner.get("name"):
            return str(inner["name"])
        return str(item.get("name") or "")
    return str(getattr(item, "name", "") or "")


class NoSandboxPlugin(SandboxPlugin):
    """不额外限制。**默认** —— 主流程要的就是「什么都能干」。

    装这个插件的意思是「显式声明没有边界策略」，
    而不是「忘了配」。区别在于：
    忘了配 → ``kernel.check()`` 会报缺；显式声明 → 清单里明明白白写着。
    """

    name = "无限制"
    description = "所有能力可用（高危动作仍走确认）"


class ScreenOffPlugin(SandboxPlugin):
    """摘掉屏幕相关能力 —— 用户那句「不操控主屏幕」的精确实现。

    效果：文件、命令、MCP、代码能力**一个不少**，碰不到屏幕一像素。
    这是实测下来最贴近用户需求的一个策略。
    """

    name = "不动屏幕"
    description = "摘掉截图与鼠标键盘操作，其余能力不受影响"
    # 工具名那一套（模型直接调的）+ 动作名那一套（规划/技能走的）
    blocked = ("screen.", "gui.",
               "screenshot", "list_windows", "focus_window", "list_controls",
               "click_control", "type_text", "press_keys", "click_at",
               "scroll_screen", "drag_to")

    def note(self) -> str:
        return ("已关掉看屏幕和操控鼠标键盘 —— 文件、命令、代码能力照常。"
                "要看屏幕，去设置里开。")


class ReadOnlyPlugin(SandboxPlugin):
    """只读模式。**演示和试用时用这个。**

    特点：不只是「拦写」，而是**从清单里去掉所有写操作**。
    这样它连试都不会试。
    """

    name = "只读"
    description = "只能看和查，不能改任何东西（演示、试用时用）"
    blocked = (
        # —— 动作名那一套
        "fs.write", "fs.move", "fs.mkdir", "fs.delete", "fs.delete_path",
        "cmd.run", "cmd.powershell",
        "excel.write_cells", "excel.pivot", "excel.chart",
        "ppt.export_pdf", "image.generate", "image.edit",
        # 邮箱：读信是「查」，草稿和发送是「往外改」——
        # 只读模式连草稿都不让起，起了也发不出去，白费一步。
        "mail.draft", "mail.send",
        "screen.", "gui.",
        # —— 工具名那一套（模型实际调的就是这些，只写上面那套等于没挡）
        "write_file", "make_dir", "move_path", "delete_path",
        "restore_recycle",                    # 从回收站拿回来 = 往磁盘写
        "open_app", "close_app",              # 起进程、关程序都算改
        "chart.",                             # 画图和插图都会写文件
    )
    # 截图、开程序这类「看着无害」的也在上面挡了：只读的意思就是
    # 「这台机器上的东西回去以后和来时一样」，演示时这一点必须能承诺。

    def note(self) -> str:
        return ("只读模式 —— 看和查可以，改和删都做不了（也不起新程序、"
                "不外发邮件）。要改东西就在设置里把边界换回「无限制」。"
                "注意它管不到你自己接的 MCP：那些工具做什么由服务器决定，"
                "要只读就别接会写文件的那几个。")


__all__ = [
    "NoSandboxPlugin",
    "ReadOnlyPlugin",
    "SandboxPlugin",
    "ScreenOffPlugin",
]
