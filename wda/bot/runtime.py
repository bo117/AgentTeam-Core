"""当前进程里的总线和适配器。路由装上之后才有。"""

from __future__ import annotations

from typing import Any


class Runtime:
    bus: Any = None
    adapter: Any = None


runtime = Runtime()
