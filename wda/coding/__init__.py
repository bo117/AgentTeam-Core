"""代码能力 —— 这是本项目的第一能力。

为什么单独一个包
--------------
代码任务和「开个软件」「看个表」根本不是一类活：

    办公任务   一轮就完事（读表 → 变换 → 写出），不需要来回
    代码任务   **必须来回**：看代码 → 改 → 跑 → 看报错 → 再改

把代码塞进办公那套「一次规划、顺序执行」的模型里，等于让它闭着眼睛改。
所以这里是自己的一套循环（engine.py），有自己的工具（tools.py）、
自己的上下文构建（workspace.py）、自己的三个角色提示词（prompts.py）。

能力边界
-------
  · 能读写工作区里的任意源码文件
  · 能跑命令（走统一的安全闸门，高危要确认）
  · **改完强制验证** —— 这是和玩具的分界线
  · max 档会出多份方案选优 + 独立评审
"""

from .engine import EFFORT, CodingEngine, CodingResult
from .workspace import Workspace, find_project_root
from . import verify

__all__ = [
    "EFFORT",
    "CodingEngine",
    "CodingResult",
    "Workspace",
    "find_project_root",
    "verify",
]
