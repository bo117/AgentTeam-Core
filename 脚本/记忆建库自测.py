"""记忆建库白名单、脱敏、去重与不覆盖写入回归。"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.knowledge import memory_document, write_memory_document

memory_entries = [
    SimpleNamespace(label=lambda: "偏好", text="喜欢结论放第一句"),
    SimpleNamespace(label=lambda: "事实", text="API Key 是 sk-testsecret123"),
    SimpleNamespace(label=lambda: "偏好", text="喜欢结论放第一句"),
]
memory = SimpleNamespace(recent=lambda n: memory_entries)
profile = SimpleNamespace(all_entries=lambda: [
    ("偏好", "回复使用中文"),
    ("模型网关", "api_key=should-not-export"),
])
tasks = SimpleNamespace(done_tasks=lambda: [
    SimpleNamespace(id=1, title="完成知识库验收 password=tasksecret", done_at=2, execution_result="raw tool output"),
    SimpleNamespace(id=2, title="完成界面回归", done_at=1),
])

with patch("wda.memory.store.get_memory", return_value=memory), \
     patch("wda.profile.get_profile", return_value=profile), \
     patch("wda.tasks.get_tasks", return_value=tasks):
    counts, content, digest = memory_document("me", {"memory": True, "profile": True, "tasks": True})
    assert counts == {"memory": 2, "profile": 1, "tasks": 2}, counts
    assert "喜欢结论放第一句" in content and content.count("喜欢结论放第一句") == 1
    assert "回复使用中文" in content and "完成界面回归" in content
    assert "should-not-export" not in content and "模型网关" not in content
    assert "sk-testsecret123" not in content and "tasksecret" not in content
    assert "raw tool output" not in content and len(digest) == 64
    _, same_content, same_digest = memory_document("me", {"memory": True, "profile": True, "tasks": True})
    assert same_content == content and same_digest == digest
    memory_entries.append(SimpleNamespace(label=lambda: "事实", text="新增记忆"))
    _, changed_content, changed_digest = memory_document("me", {"memory": True, "profile": True, "tasks": True})
    assert changed_content != content and changed_digest != digest
    empty_counts, _, _ = memory_document("me", {"memory": False, "profile": False, "tasks": False})
    assert empty_counts == {"memory": 0, "profile": 0, "tasks": 0}

with tempfile.TemporaryDirectory(prefix="agentteam-memory-kb-") as tmp:
    first = write_memory_document(Path(tmp), content)
    second = write_memory_document(Path(tmp), content)
    assert first.name == "AgentTeam-记忆知识库.md"
    assert second.name == "AgentTeam-记忆知识库-1.md"
    assert first.read_text(encoding="utf-8") == content
print("PASS 记忆建库白名单/脱敏/去重/不覆盖 12/12")
