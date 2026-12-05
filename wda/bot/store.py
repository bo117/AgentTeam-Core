"""界面自己的小账本：偏好、分组、头像、背景、密钥、令牌、用量。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..config import DATA_DIR

DIR = DATA_DIR / "界面"


def _path(name: str) -> Path:
    DIR.mkdir(parents=True, exist_ok=True)
    return DIR / name


def read_json(name: str, default: Any) -> Any:
    path = _path(name)
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if type(data) is type(default):
                return data
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return default


def write_json(name: str, data: Any) -> None:
    path = _path(name)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
