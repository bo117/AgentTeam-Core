"""空间文档路径解析的自测：**只许解析到给定目录里面**。

这个函数是给「列出 / 下载 / 搜索空间文档」用的，入参来自请求。
放行一个 `../` 就等于把整个磁盘变成可下载目录，所以断言都打在越界上。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.space_files import space_file  # noqa: E402


def test_inside_file_is_returned(tmp_path: Path) -> None:
    target = tmp_path / "报告.md"
    target.write_text("hi", encoding="utf-8")
    assert space_file(tmp_path, "报告.md") == target.resolve()


def test_nested_file_is_returned(tmp_path: Path) -> None:
    nested = tmp_path / "子目录" / "a.txt"
    nested.parent.mkdir()
    nested.write_text("hi", encoding="utf-8")
    assert space_file(tmp_path, "子目录/a.txt") == nested.resolve()


def test_parent_traversal_rejected(tmp_path: Path) -> None:
    outside = tmp_path.parent / "外面.txt"
    outside.write_text("secret", encoding="utf-8")
    assert space_file(tmp_path, "../外面.txt") is None


def test_absolute_path_rejected(tmp_path: Path) -> None:
    absolute = tmp_path / "a.txt"
    absolute.write_text("hi", encoding="utf-8")
    assert space_file(tmp_path, str(absolute)) is None


def test_drive_letter_rejected(tmp_path: Path) -> None:
    assert space_file(tmp_path, "C:/Windows/win.ini") is None


def test_hidden_parts_rejected(tmp_path: Path) -> None:
    hidden = tmp_path / ".git" / "config"
    hidden.parent.mkdir()
    hidden.write_text("hi", encoding="utf-8")
    assert space_file(tmp_path, ".git/config") is None


def test_missing_file_returns_none(tmp_path: Path) -> None:
    assert space_file(tmp_path, "不存在.txt") is None
