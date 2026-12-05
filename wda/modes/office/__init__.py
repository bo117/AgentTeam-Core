"""办公模式：Excel / PPT 处理。

  - ``excel_ops``  openpyxl + pandas 的 Excel 引擎（读写/公式/透视/合并/清洗/图表）
  - ``ppt_ops``    python-pptx 的 PPT 引擎（读结构/生成/改母版/换主题/导出 PDF）
  - ``runner``     自然语言 -> 操作序列 -> 本地执行 -> 结果校验
  - ``handler``    模式入口
"""

from .handler import OfficeMode
from .runner import OfficePlan, execute, plan, verify, workspace_context

__all__ = ["OfficeMode", "OfficePlan", "execute", "plan", "verify", "workspace_context"]
