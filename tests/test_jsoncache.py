"""JSON 缓存的自测：缓存必须「文件一变就失效」，不能靠等过期。

这几个断言打的是真入口 `wda.jsoncache.load`，但每条都配一次真实的写盘动作 ——
只测「读两次是同一个对象」，等于没测到缓存最容易错的那一面。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda import jsoncache  # noqa: E402


def _write(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_cache_hits_without_rereading(tmp_path: Path) -> None:
    target = tmp_path / "a.json"
    # 两个值必须是**同样的字节数**，否则 size 变了缓存自然失效，测不到 mtime 那一侧。
    _write(target, {"v": "1"})
    jsoncache.invalidate()
    first = jsoncache.load(target)
    assert first == {"v": "1"}
    # 把盘上的内容换成等长的另一份，再把 mtime 改回去 —— 模拟「文件其实没变」的重复读
    stamp = target.stat()
    _write(target, {"v": "9"})
    import os

    os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    again = jsoncache.load(target)
    assert again == {"v": "1"}, "mtime 与大小都没变时应当复用缓存"


def test_cache_misses_after_write(tmp_path: Path) -> None:
    target = tmp_path / "b.json"
    jsoncache.invalidate()
    _write(target, {"v": 1})
    assert jsoncache.load(target) == {"v": 1}
    time.sleep(0.01)
    _write(target, {"v": 2})
    assert jsoncache.load(target) == {"v": 2}, "写盘之后必须读到新值"


def test_missing_file_returns_default(tmp_path: Path) -> None:
    assert jsoncache.load(tmp_path / "nope.json", {"x": 1}) == {"x": 1}


def test_broken_file_returns_default_and_is_not_cached(tmp_path: Path) -> None:
    target = tmp_path / "c.json"
    target.write_text("{ 这不是 JSON", encoding="utf-8")
    assert jsoncache.load(target, None) is None
    time.sleep(0.01)
    _write(target, {"fixed": True})
    assert jsoncache.load(target) == {"fixed": True}, "坏文件修好之后不能还读旧缓存"


def test_copy_value_protects_cache(tmp_path: Path) -> None:
    target = tmp_path / "d.json"
    _write(target, {"items": [1, 2]})
    jsoncache.invalidate()
    one = jsoncache.load(target, None, copy_value=True)
    one["items"].append(3)
    two = jsoncache.load(target, None, copy_value=True)
    assert two == {"items": [1, 2]}, "调用方改了副本，不该污染缓存"


def test_session_and_room_readers_see_writes(tmp_path: Path, monkeypatch) -> None:
    """真的走一遍会话与群聊的读取函数，确认缓存没让「刚写完读不到」。"""
    from wda import groups

    monkeypatch.setattr(groups, "DIR", tmp_path / "rooms")
    groups.DIR.mkdir()
    jsoncache.invalidate()
    room = groups.create_room("缓存验证", ["chief"])
    assert groups.get_room(room["id"]) is not None
    time.sleep(0.01)
    updated = dict(room)
    updated["name"] = "改过的名字"
    groups._write(updated)
    assert groups.get_room(room["id"])["name"] == "改过的名字"
