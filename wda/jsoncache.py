"""按「文件变没变」缓存的 JSON 读取。

为什么要有这一层
----------------
团队状态一次要读 50 多个 JSON：25 个会话文件、群聊、工作流、员工配置、界面小账本。
每个都 `read_text` + `json.loads` 一遍，单次 11 ms。而界面的 SSE 每一跳（1.5 秒）
都要算一遍团队状态 —— 开着两个窗口，每秒就有十几次这样的重复劳动。

缓存键是 `(mtime_ns, size)`，不是时间戳过期：
**过期时间会让「刚改完立刻读」读到旧值**，而这里的判据是「文件变没变」。

约定
----
默认返回缓存里那份对象，调用方**不要原地改它**。确实要改的，传 `copy_value=True`
（员工配置那种会被规范化改写的就走这条）。写盘会改 mtime，下一次读自然重新解析。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

#: 路径 -> (mtime_ns, size, 解析结果)
_CACHE: dict[str, tuple[int, int, Any]] = {}

#: 上限只是防止长时间运行把内存吃满；超了直接清空，不维护 LRU。
_MAX_ENTRIES = 2048


def load(path: str | Path, default: Any = None, *, copy_value: bool = False) -> Any:
    """读一个 JSON 文件；文件没变就复用上次解析的结果。"""
    target = Path(path)
    try:
        stat = target.stat()
    except OSError:
        return default
    key = str(target)
    cached = _CACHE.get(key)
    if cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return copy.deepcopy(cached[2]) if copy_value else cached[2]
    try:
        value = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        # 读坏了别缓存：修好之后下一次就该读到新内容。
        _CACHE.pop(key, None)
        return default
    if len(_CACHE) >= _MAX_ENTRIES:
        _CACHE.clear()
    _CACHE[key] = (stat.st_mtime_ns, stat.st_size, value)
    return copy.deepcopy(value) if copy_value else value


def invalidate(path: str | Path | None = None) -> None:
    """主动作废：删除或改名之后用得上（mtime 检查覆盖不到「路径消失」的情况）。"""
    if path is None:
        _CACHE.clear()
        return
    _CACHE.pop(str(path), None)


def stats() -> dict[str, int]:
    """给自测用：缓存里现在有多少条。"""
    return {"entries": len(_CACHE)}
