"""日志：控制台（rich 彩色）+ 文件（按天滚动）双通道。"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

from .config import LOG_DIR

_FMT = "%(asctime)s | %(levelname)-7s | %(name)-22s | %(message)s"
_DATEFMT = "%H:%M:%S"

_configured = False
_log_file: Path | None = None


def setup_logging(level: str = "INFO") -> Path:
    """初始化根 logger，返回本次日志文件路径。重复调用安全。"""
    global _configured, _log_file
    if _configured and _log_file:
        return _log_file

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    for h in list(root.handlers):
        root.removeHandler(h)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter(_FMT, _DATEFMT))
    root.addHandler(console)

    _log_file = LOG_DIR / f"agent-{datetime.now():%Y%m%d}.log"
    fh = logging.FileHandler(_log_file, encoding="utf-8")
    fh.setFormatter(logging.Formatter(_FMT, _DATEFMT))
    root.addHandler(fh)

    # 降噪：uvicorn / httpx 的例行日志
    for noisy in ("httpx", "httpcore", "uvicorn.access", "asyncio", "websockets.client"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _configured = True
    return _log_file


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
