"""系统控制模式：打开/关闭软件、看文件、跑命令、截图、看电脑状态。"""

from ..base import ModeContext
from .desktop_ops import ACTIONS, OpResult, dispatch
from .handler import SystemMode

__all__ = ["ModeContext", "ACTIONS", "OpResult", "dispatch", "SystemMode"]
