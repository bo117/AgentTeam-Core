"""知识混合检索与公开科研工具的离线回归。"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"：{detail}" if detail and not ok else ""))


from wda import research  # noqa: E402
from wda.knowledge import KnowledgeIndex, get_index  # noqa: E402
from wda.spaces import get_spaces  # noqa: E402
from wda.toolkit import _employee_tool_policy, _knowledge_search, local_schemas  # noqa: E402

with tempfile.TemporaryDirectory(prefix="agentteam-knowledge-") as tmp:
    root = Path(tmp)
    doc = root / "研究笔记.md"
    doc.write_text(
        "大语言模型的对齐训练需要高质量反馈。Transformer 使用注意力机制处理序列。\n\n"
        "第二段记录评测方法：先人工标注，再计算准确率与召回率。",
        encoding="utf-8",
    )
    index = KnowledgeIndex("space-test", root)
    status = index.refresh()
    check("资料文件已索引", status["indexed"] == 1, str(status))
    record = index.file_record("研究笔记.md")
    chunks = (record or {}).get("chunks") or []
    check("分块带稀疏向量", bool(chunks) and all(chunk.get("vector") for chunk in chunks))
    check("分块保持句子边界", bool(chunks) and "注意力机制" in chunks[0]["text"])
    rows = index.search("注意力 机制", limit=5)
    check("混合检索返回正文", bool(rows) and "Transformer" in rows[0]["text"], str(rows[:1]))
    check("检索结果带向量分", bool(rows) and float(rows[0].get("vector_score") or 0) > 0)

    index_path = root / ".knowledge" / "index.json"
    raw = json.loads(index_path.read_text(encoding="utf-8"))
    for chunk in raw["files"]["研究笔记.md"]["chunks"]:
        chunk.pop("vector", None)
    index_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    old_rows = index.search("准确率", limit=5)
    check("旧索引无向量仍可检索", bool(old_rows) and "准确率" in old_rows[0]["text"])

    spaces = get_spaces()
    space = spaces.active("me")
    space_file = spaces.dir(space.slug) / "科研工具接线.md"
    space_file.write_text("当前空间的验收记录：接口回归全部通过。", encoding="utf-8")
    try:
        get_index(space.slug, spaces.dir(space.slug)).refresh()
        ok, text = _knowledge_search(
            {"query": "接口回归"},
            {"uid": "me", "space_id": space.slug, "session_key": "local:me"},
        )
        check("Agent 可检索当前空间资料", ok and "验收记录" in text and "科研工具接线.md" in text, text)
    finally:
        space_file.unlink(missing_ok=True)

atom = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Attention Is All You Need</title><published>2017-06-12T00:00:00Z</published>
<author><name>Ashish Vaswani</name></author><category term="cs.CL"/>
<summary>We propose a new network architecture based entirely on attention mechanisms.</summary>
<link href="https://arxiv.org/abs/1706.03762"/></entry></feed>"""
with patch.object(research, "_get_limited", return_value=(200, "https://export.arxiv.org/api/query", {}, atom)):
    ok, text = research.search_papers("attention", 3)
check("arXiv 响应解析", ok and "Attention Is All You Need" in text and "1706.03762" in text, text)
with patch.object(research, "_get_limited", return_value=(200, "https://export.arxiv.org/api/query", {}, b"<!DOCTYPE feed [<!ENTITY x 'boom'>]><feed/>")):
    ok, text = research.search_papers("attention")
check("拒绝 XML DTD 与实体", not ok and "拒绝" in text, text)

for url in (
    "http://example.com", "https://127.0.0.1/", "https://10.0.0.1/",
    "https://169.254.169.254/", "https://localhost/", "https://user:pass@example.com/",
    "https://example.com:8443/", "file:///C:/Windows/win.ini",
):
    try:
        research._public_https_url(url)
        rejected = False
    except ValueError:
        rejected = True
    check(f"拒绝非公网 HTTPS 地址 {url}", rejected)

html = b"<html><head><style>hidden</style></head><body><h1>Title</h1><p>Hello <b>world</b></p><script>alert(1)</script></body></html>"
with patch.object(research, "_public_https_url", return_value="https://example.com/"), patch.object(
    research, "_get_limited", return_value=(200, "https://example.com/", {"content-type": "text/html"}, html)
):
    ok, text = research.fetch_page("https://example.com/")
check("网页正文提取并去脚本", ok and "Title" in text and "Hello" in text and "alert" not in text, text)

names = {item["function"]["name"] for item in local_schemas()}
check("科研与知识工具进入模型清单", {"research.search_papers", "research.fetch_page", "knowledge.search"} <= names)
_, allowed, _ = _employee_tool_policy("skill_specialist")
check("信息核验岗位获得科研与知识只读工具", {"research.search_papers", "research.fetch_page", "knowledge.search"} <= (allowed or set()))
check("信息核验岗位未获得写文件权限", "write_file" not in (allowed or set()))

print(f"\n结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    raise SystemExit(1)
