"""绑定到空间目录的本地混合检索索引。

索引文件永远位于 ``<空间>/.knowledge/index.json``，只记录空间内相对路径，
避免把本机绝对路径写进可迁移的数据。检索融合关键词与本地稀疏哈希向量，
不依赖外部向量服务；旧的无向量索引仍可检索。
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import time
import uuid
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from .contracts import SCHEMA_VERSION, atomic_write_json, make_record, read_json
from .logging_setup import get_logger

log = get_logger("knowledge")

INDEX_DIRNAME = ".knowledge"
INDEX_NAME = "index.json"
MAX_FILE_BYTES = 4 * 1024 * 1024
CHUNK_SIZE = 1400
CHUNK_OVERLAP = 160
TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".yaml", ".yml",
    ".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".htm", ".css", ".xml", ".log",
    ".ini", ".toml", ".sql", ".sh", ".bat", ".cmd",
}
DOCX_EXTENSIONS = {".docx"}
PDF_EXTENSIONS = {".pdf"}
_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_WORD_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{1,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_SENTENCE_RE = re.compile(r"[^。！？!?；;\n]*(?:[。！？!?；;\n]+|$)")
_VECTOR_DIM = 256


def index_path(space_dir: Path) -> Path:
    return Path(space_dir) / INDEX_DIRNAME / INDEX_NAME


def _inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        raw = archive.read("word/document.xml")
    root = ElementTree.fromstring(raw)
    parts: list[str] = []
    for node in root.iter():
        if node.tag == f"{_WORD_NS}t" and node.text:
            parts.append(node.text)
        elif node.tag == f"{_WORD_NS}p":
            parts.append("\n")
    return "".join(parts)


def _pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        return ""
    try:
        return "\n".join((page.extract_text() or "") for page in PdfReader(str(path)).pages)
    except Exception:  # noqa: BLE001
        return ""


def _read_text(path: Path) -> tuple[str, str]:
    suffix = path.suffix.lower()
    if suffix in DOCX_EXTENSIONS:
        try:
            return _docx_text(path), "docx"
        except Exception:  # noqa: BLE001
            return "", "parse_error"
    if suffix in PDF_EXTENSIONS:
        text = _pdf_text(path)
        return (text, "pdf") if text else ("", "unsupported")
    if suffix not in TEXT_EXTENSIONS:
        return "", "unsupported"
    try:
        raw = path.read_bytes()
        if b"\x00" in raw[:4096]:
            return "", "binary"
        return raw.decode("utf-8-sig", errors="replace"), "text"
    except OSError:
        return "", "read_error"


def _tokens(text: str) -> list[str]:
    words = [token.lower() for token in _WORD_RE.findall(text)]
    chars = _CJK_RE.findall(text)
    return words + chars + [left + right for left, right in zip(chars, chars[1:])]


def _keywords(text: str, limit: int = 16) -> list[str]:
    return [token for token, _ in Counter(_tokens(text)).most_common(limit)]


def _embed(text: str) -> dict[int, float]:
    counts = Counter(_tokens(text))
    vector: dict[int, float] = {}
    for token, count in counts.items():
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "big") % _VECTOR_DIM
        sign = 1.0 if digest[4] & 1 else -1.0
        vector[bucket] = vector.get(bucket, 0.0) + sign * (1.0 + math.log(count))
    norm = math.sqrt(sum(value * value for value in vector.values()))
    return {bucket: value / norm for bucket, value in vector.items() if value and norm}


def _cosine(left: dict[int, float], right: Any) -> float:
    if not isinstance(right, list):
        return 0.0
    return sum(float(left.get(int(index), 0.0)) * float(weight)
               for index, weight in right if isinstance(index, int) and isinstance(weight, (int, float)))


def _chunks(text: str) -> list[dict[str, Any]]:
    clean = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not clean:
        return []
    sentences: list[tuple[int, str]] = []
    for match in _SENTENCE_RE.finditer(clean):
        raw = match.group(0)
        sentence = raw.strip()
        if sentence:
            sentences.append((match.start() + len(raw) - len(raw.lstrip()), sentence))
    pieces: list[tuple[int, str]] = []
    current = ""
    start = 0
    for sentence_start, sentence in sentences:
        if len(sentence) > CHUNK_SIZE:
            if current:
                pieces.append((start, current))
                current = ""
            for offset in range(0, len(sentence), CHUNK_SIZE):
                piece = sentence[offset:offset + CHUNK_SIZE]
                if piece.strip():
                    pieces.append((sentence_start + offset, piece))
            start = sentence_start + max(0, len(sentence) - CHUNK_OVERLAP)
            current = sentence[-CHUNK_OVERLAP:] if CHUNK_OVERLAP else ""
            continue
        if current and len(current) + len(sentence) > CHUNK_SIZE:
            pieces.append((start, current))
            overlap = current[-CHUNK_OVERLAP:] if CHUNK_OVERLAP else ""
            start += max(0, len(current) - len(overlap))
            current = overlap
        if not current:
            start = sentence_start
        current += sentence
    if current.strip():
        pieces.append((start, current))

    out: list[dict[str, Any]] = []
    for start, piece in pieces:
        piece = piece.strip()
        if not piece:
            continue
        out.append({
            "id": f"chunk-{len(out) + 1}",
            "start": start,
            "end": min(len(clean), start + len(piece)),
            "text": piece,
            "keywords": _keywords(piece),
            "vector": sorted(_embed(piece).items()),
        })
    return out


def _files(root: Path) -> list[Path]:
    out: list[Path] = []
    try:
        candidates = root.rglob("*")
    except OSError:
        return out
    for path in candidates:
        if not path.is_file() or INDEX_DIRNAME in path.relative_to(root).parts:
            continue
        try:
            if _inside(root, path) and not path.name.startswith("."):
                out.append(path)
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda item: str(item).lower())


class KnowledgeIndex:
    def __init__(self, space_id: str, space_dir: Path) -> None:
        self.space_id = str(space_id or "")
        self.root = Path(space_dir).resolve()
        self.path = index_path(self.root)

    def _base(self) -> dict[str, Any]:
        raw = read_json(self.path, {})
        if not isinstance(raw, dict):
            raw = {}
        raw.setdefault("schema_version", SCHEMA_VERSION)
        raw.setdefault("id", f"knowledge_{self.space_id}")
        raw.setdefault("type", "knowledge")
        raw.setdefault("space_id", self.space_id)
        raw.setdefault("files", {})
        raw.setdefault("updated_at", 0.0)
        return raw

    def refresh(self) -> dict[str, Any]:
        old = self._base()
        old_files = old.get("files") if isinstance(old.get("files"), dict) else {}
        current: dict[str, Any] = {}
        added = changed = unchanged = 0
        for path in _files(self.root):
            try:
                stat = path.stat()
                rel = str(path.relative_to(self.root)).replace("\\", "/")
                size = int(stat.st_size)
                mtime_ns = int(stat.st_mtime_ns)
                previous = old_files.get(rel) if isinstance(old_files.get(rel), dict) else {}
                if (previous.get("size") == size and previous.get("mtime_ns") == mtime_ns
                        and previous.get("sha256")):
                    current[rel] = previous
                    unchanged += 1
                    continue
                digest = _hash(path)
                text, kind = _read_text(path) if size <= MAX_FILE_BYTES else ("", "too_large")
                chunks = _chunks(text)
                current[rel] = {
                    "rel": rel,
                    "name": path.name,
                    "size": size,
                    "mtime": float(stat.st_mtime),
                    "mtime_ns": mtime_ns,
                    "sha256": digest,
                    "kind": kind,
                    "status": "indexed" if chunks or kind in {"text", "docx", "pdf"} else kind,
                    "chunks": chunks,
                    "keywords": _keywords(text),
                    "updated_at": time.time(),
                }
                if previous:
                    changed += 1
                else:
                    added += 1
            except (OSError, ValueError) as exc:
                log.debug("索引文件失败 %s: %s", path, exc)
        removed = len(set(old_files) - set(current))
        data = make_record(
            "knowledge", record_id=f"knowledge_{self.space_id}",
            status="ready", space_id=self.space_id,
            files=current,
            updated_at=time.time(),
            stats={
                "files": len(current), "indexed": sum(1 for f in current.values() if f.get("status") == "indexed"),
                "added": added, "changed": changed, "removed": removed, "unchanged": unchanged,
            },
        )
        atomic_write_json(self.path, data)
        return self.status(data)

    def status(self, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or self._base()
        stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
        return {
            "space_id": self.space_id,
            "index_path": str(self.path),
            "updated_at": float(data.get("updated_at") or 0),
            "files": int(stats.get("files", len(data.get("files") or {}))),
            "indexed": int(stats.get("indexed", 0)),
            "added": int(stats.get("added", 0)),
            "changed": int(stats.get("changed", 0)),
            "removed": int(stats.get("removed", 0)),
            "unchanged": int(stats.get("unchanged", 0)),
            "ready": bool(data.get("updated_at")),
            "schema_version": int(data.get("schema_version", SCHEMA_VERSION)),
        }

    def search(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        query = str(query or "").strip()
        if not query:
            return []
        data = self._base()
        terms = [item.lower() for item in _tokens(query)] or [query.lower()]
        query_vector = _embed(query)
        rows: list[dict[str, Any]] = []
        for rel, item in (data.get("files") or {}).items():
            if not isinstance(item, dict):
                continue
            for chunk in item.get("chunks") or []:
                if not isinstance(chunk, dict):
                    continue
                text = str(chunk.get("text") or "")
                low = text.lower()
                score = sum(low.count(term) for term in terms)
                if query.lower() in low:
                    score += 3
                score += sum(1 for term in terms if term in (chunk.get("keywords") or []))
                vector_score = _cosine(query_vector, chunk.get("vector"))
                score += 8.0 * vector_score
                if score <= 0:
                    continue
                rows.append({
                    "score": round(score, 6),
                    "vector_score": round(vector_score, 6),
                    "space_id": self.space_id,
                    "source": {"rel": rel, "name": item.get("name", Path(rel).name)},
                    "chunk_id": chunk.get("id", ""),
                    "text": text[:3000],
                    "start": chunk.get("start", 0),
                    "end": chunk.get("end", 0),
                })
        rows.sort(key=lambda row: (-float(row["score"]), str(row.get("source", {}).get("rel", ""))))
        return rows[: max(1, min(100, int(limit or 20)))]

    def file_record(self, rel: str) -> dict[str, Any] | None:
        rel = str(rel or "").replace("\\", "/").strip().lstrip("/")
        return (self._base().get("files") or {}).get(rel)

    def files(self) -> list[dict[str, Any]]:
        """索引里每个文件的摘要，供界面列清单（不吐片段正文）。"""
        data = self._base()
        out: list[dict[str, Any]] = []
        for rel, item in (data.get("files") or {}).items():
            if not isinstance(item, dict):
                continue
            out.append({
                "rel": rel,
                "name": item.get("name") or Path(rel).name,
                "size": int(item.get("size") or 0),
                "kind": item.get("kind") or "",
                "status": item.get("status") or "",
                "chunks": len(item.get("chunks") or []),
                "mtime": float(item.get("mtime") or 0),
            })
        return sorted(out, key=lambda row: row["rel"].lower())


def get_index(space_id: str, space_dir: Path) -> KnowledgeIndex:
    return KnowledgeIndex(space_id, space_dir)


def memory_document(uid: str, sources: dict[str, Any]) -> tuple[dict[str, int], str, str]:
    """把白名单记忆来源整理成可预览、可检索的 Markdown。"""
    from .collab import redact

    selected = {name: bool((sources or {}).get(name)) for name in ("memory", "profile", "tasks")}
    sections: dict[str, list[str]] = {name: [] for name in ("长期记忆", "档案规则", "已完成任务")}
    seen: set[str] = set()

    def add(target: str, label: str, value: Any) -> None:
        text = redact(str(value or "")).strip()
        if not text:
            return
        key = re.sub(r"\s+", " ", text).casefold()
        if key in seen:
            return
        seen.add(key)
        sections[target].append(f"- 【{label}】{text}")

    if selected["memory"]:
        from .memory.store import get_memory

        for entry in get_memory(uid).recent(200):
            add("长期记忆", entry.label(), entry.text)
    if selected["profile"]:
        from .profile import get_profile

        for section, text in get_profile(uid).all_entries():
            if section in {"模型网关", "网关"}:
                continue
            add("档案规则", section, text)
    if selected["tasks"]:
        from .tasks import get_tasks

        for task in sorted(get_tasks(uid).done_tasks(), key=lambda item: item.done_at or 0, reverse=True)[:100]:
            add("已完成任务", "任务", f"#{task.id} {task.title}")

    counts = {
        "memory": len(sections["长期记忆"]),
        "profile": len(sections["档案规则"]),
        "tasks": len(sections["已完成任务"]),
    }
    total = sum(counts.values())
    lines = [
        "<!-- Generated by AgentTeam from approved local memory sources. -->",
        "# AgentTeam 记忆知识库",
        "",
        f"来源：长期记忆 {counts['memory']} 条 · 档案规则 {counts['profile']} 条 · 已完成任务 {counts['tasks']} 条",
        "",
        "> 本文件只包含白名单记忆来源；不包含聊天原始记录、推理过程、工具原始输出或凭据。",
        "",
    ]
    budget = 50000
    for title, entries in sections.items():
        if not entries:
            continue
        lines.extend([f"## {title}", ""])
        for entry in entries:
            if sum(len(line) for line in lines) + len(entry) > budget:
                lines.append("- （内容过长，剩余条目未导入）")
                break
            lines.append(entry)
        lines.append("")
    content = redact("\n".join(lines).strip() + "\n")
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return counts, content, digest


def write_memory_document(space_dir: Path, content: str) -> Path:
    directory = Path(space_dir)
    directory.mkdir(parents=True, exist_ok=True)
    base = directory / "AgentTeam-记忆知识库.md"
    target = base
    index = 1
    while target.exists():
        target = directory / f"AgentTeam-记忆知识库-{index}.md"
        index += 1
    temporary = directory / f".{target.name}.{uuid.uuid4().hex}.tmp"
    temporary.write_text(content, encoding="utf-8")
    os.replace(temporary, target)
    return target


__all__ = ["KnowledgeIndex", "get_index", "index_path", "memory_document", "write_memory_document"]
