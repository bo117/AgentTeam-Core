"""档案精确删除回归，避免删除一条时误删包含它的更长条目。"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.profile import ProfileStore

with tempfile.TemporaryDirectory(prefix="agentteam-profile-") as tmp:
    with patch("wda.profile.PROFILE_DIR", Path(tmp)):
        store = ProfileStore("me")
        store.add("abc")
        store.add("abcdef")
        removed = store.remove_exact("abc")
        entries = [text for _, text in store.all_entries()]
        assert removed == 1, removed
        assert entries == ["abcdef"], entries
        assert store.remove_exact("不存在") == 0
print("PASS 档案精确删除 4/4")
