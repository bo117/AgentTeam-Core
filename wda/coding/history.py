"""项目隔离的本地版本历史；不依赖 Git。"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


HISTORY_DIRNAME = "版本记录"
MAX_HISTORY_BYTES = 400_000
_SENSITIVE_PARTS = re.compile(
    r"(^|[._-])(env|secret|secrets|credential|credentials|password|passwd|token|apikey|api_key|配置|凭据|密钥)([._-]|$)",
    re.IGNORECASE,
)
_SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx"}
_SENSITIVE_NAMES = {".env", "config.json", "config.yaml", "config.yml", "settings.json", "credentials.json"}
_LOCK_NAME = ".索引.lock"


class HistoryError(ValueError):
    pass


def is_sensitive_path(rel: str) -> bool:
    """敏感路径不进入历史；调用方必须把拒绝原因告诉用户。"""
    parts = [p.lower() for p in rel.replace("\\", "/").split("/") if p]
    for part in parts:
        if part in _SENSITIVE_NAMES or Path(part).suffix.lower() in _SENSITIVE_SUFFIXES:
            return True
        stem = Path(part).stem
        if (_SENSITIVE_PARTS.search(part) or _SENSITIVE_PARTS.search(stem)
                or any(word in part for word in ("配置", "凭据", "密钥"))):
            return True
    return False


class VersionHistory:
    """每个工作区一份 `.workbuddy/版本记录`，对象按 SHA-256 去重。"""

    def __init__(self, workspace, *, max_bytes: int = MAX_HISTORY_BYTES) -> None:
        self.ws = workspace
        self.max_bytes = max_bytes
        self.base = self.ws.root / ".workbuddy" / HISTORY_DIRNAME
        self.objects = self.base / "对象"
        self.meta = self.base / "索引.json"
        self.lock = self.base / _LOCK_NAME
        self._prepare_dirs()

    def _prepare_dirs(self) -> None:
        for p in (self.ws.root / ".workbuddy", self.base, self.objects):
            if p.exists() and self.ws.is_reparse(p):
                raise HistoryError(f"历史目录是符号链接/重解析路径，拒绝使用：{p}")
            p.mkdir(exist_ok=True)

    def _load(self) -> list[dict[str, Any]]:
        if not self.meta.exists():
            return []
        if self.ws.is_reparse(self.meta):
            raise HistoryError("历史索引是符号链接/重解析路径")
        try:
            data = json.loads(self.meta.read_text(encoding="utf-8"))
            if data.get("schema") != 1 or not isinstance(data.get("records"), list):
                raise ValueError
            if data.get("project") != self._project_id():
                raise ValueError
            records = data["records"]
            if any(not isinstance(r, dict) for r in records):
                raise ValueError
            return records
        except (OSError, ValueError, TypeError, AttributeError, UnicodeError, json.JSONDecodeError) as exc:
            raise HistoryError(f"历史索引损坏，未执行操作：{self.meta}") from exc

    def _project_id(self) -> str:
        return hashlib.sha256(str(self.ws.root).encode("utf-8")).hexdigest()

    @staticmethod
    def sha256(data: bytes | str | None) -> str | None:
        if data is None:
            return None
        if isinstance(data, str):
            data = data.encode("utf-8")
        return hashlib.sha256(data).hexdigest()

    def _canonical_rel(self, rel: str) -> str:
        raw = (rel or "").replace("\\", "/")
        if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
            raise HistoryError(f"不接受绝对路径：{rel}")
        try:
            target = self.ws.resolve(raw)
            canonical = target.resolve().relative_to(self.ws.root.resolve())
        except (ValueError, OSError) as exc:
            raise HistoryError(f"路径无法规范化：{rel}") from exc
        normalized = str(canonical).replace("\\", "/")
        if not normalized or normalized == ".":
            raise HistoryError("历史记录必须指向文件")
        return normalized

    def ensure_trackable(self, rel: str) -> str:
        normalized = self._canonical_rel(rel)
        if is_sensitive_path(normalized):
            raise HistoryError(f"拒绝写入版本历史：{normalized} 被识别为密钥/配置/凭据敏感文件")
        if normalized.lower() == ".workbuddy" or normalized.lower().startswith(".workbuddy/"):
            raise HistoryError("拒绝把版本历史目录再次写入历史")
        return normalized

    @contextmanager
    def _index_lock(self) -> Iterator[None]:
        self._prepare_dirs()
        if self.ws.is_reparse(self.lock):
            raise HistoryError("历史索引锁是符号链接/重解析路径")
        token = uuid.uuid4().hex
        try:
            fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise HistoryError("历史索引正被其他操作占用，请稍后重试") from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"{token} {os.getpid()}\n")
                fh.flush()
                os.fsync(fh.fileno())
            yield
        finally:
            try:
                if self.lock.exists() and self.ws.is_reparse(self.lock):
                    raise HistoryError("历史索引锁在释放前变成符号链接/重解析路径")
                if (self.lock.exists()
                        and self.lock.read_text(encoding="utf-8") == f"{token} {os.getpid()}\n"):
                    self.lock.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise HistoryError("无法校验或清理本次历史索引锁，拒绝继续") from exc

    def _write_object(self, data: bytes | None) -> str | None:
        if data is None:
            return None
        if len(data) > self.max_bytes:
            raise HistoryError(f"文件超过历史快照大小上限 {self.max_bytes}B，未写入历史")
        digest = self.sha256(data)
        assert digest is not None
        target = self.objects / digest
        if target.exists():
            if self.ws.is_reparse(target):
                raise HistoryError("历史对象是符号链接/重解析路径")
            if target.read_bytes() != data:
                raise HistoryError("历史对象校验失败，拒绝覆盖")
            return digest
        fd, tmp_name = tempfile.mkstemp(prefix=".对象-", dir=self.objects)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.link(tmp, target)
        except FileExistsError:
            if target.read_bytes() != data:
                raise HistoryError("历史对象哈希冲突")
        finally:
            if tmp.exists():
                tmp.unlink()
        return digest

    def prepare(self, rel: str, before: str | None) -> str | None:
        """在工作区写入前把旧内容落成对象，未完成的对象不会出现在索引中。"""
        normalized = self.ensure_trackable(rel)
        self._load()
        return self._write_object(None if before is None else before.encode("utf-8"))

    def commit(self, rel: str, before: str | None, after: str | None,
               *, operation: str = "write", prepared_before: str | None = None) -> dict[str, Any]:
        normalized = self.ensure_trackable(rel)
        before_b = None if before is None else before.encode("utf-8")
        after_b = None if after is None else after.encode("utf-8")
        if after_b is not None and len(after_b) > self.max_bytes:
            raise HistoryError(f"文件超过历史快照大小上限 {self.max_bytes}B，未写入历史")
        with self._index_lock():
            records = self._load()
            before_sha = prepared_before or self._write_object(before_b)
            after_sha = self._write_object(after_b)
            version = f"v{len(records) + 1:06d}"
            record = {
                "version": version,
                "timestamp": time.time(),
                "path": normalized,
                "operation": operation,
                "before_exists": before is not None,
                "after_exists": after is not None,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
            }
            payload = {"schema": 1, "project": self._project_id(), "records": [*records, record]}
            self._atomic_json(payload)
            return record

    def record(self, rel: str, before: str | None, after: str | None,
               *, operation: str = "write") -> dict[str, Any]:
        prepared = self.prepare(rel, before)
        return self.commit(rel, before, after, operation=operation, prepared_before=prepared)

    def _atomic_json(self, payload: dict[str, Any]) -> None:
        if self.ws.is_reparse(self.meta):
            raise HistoryError("历史索引在提交前变成符号链接/重解析路径")
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".索引-", dir=self.base)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.meta)
        finally:
            if tmp.exists():
                tmp.unlink()

    def records(self) -> list[dict[str, Any]]:
        return list(self._load())

    def get(self, version: str) -> dict[str, Any]:
        for record in self._load():
            if record.get("version") == version:
                return record
        raise HistoryError(f"不存在版本：{version}")

    def read_object(self, digest: str | None) -> bytes | None:
        if digest is None:
            return None
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise HistoryError("历史对象哈希格式错误")
        p = self.objects / digest
        if not p.exists() or self.ws.is_reparse(p):
            raise HistoryError("历史对象缺失或是重解析路径，未执行操作")
        data = p.read_bytes()
        if self.sha256(data) != digest:
            raise HistoryError("历史对象校验失败，未执行操作")
        return data

    def list_text(self, limit: int = 50) -> str:
        rows = self._load()[-max(1, min(limit, 200)):]
        if not rows:
            return "暂无版本记录。"
        return "\n".join(
            f"{r['version']}  {r['path']}  {r['operation']}  "
            f"{r.get('before_sha256') or '不存在'} -> {r.get('after_sha256') or '不存在'}"
            for r in rows
        )

    def diff_text(self, version: str, other: str | None = None,
                  path: str | None = None) -> str:
        left = self.get(version)
        right = self.get(other) if other else left
        if path and left["path"] != path and right["path"] != path:
            raise HistoryError("版本与 path 不匹配")
        if left["path"] != right["path"]:
            raise HistoryError("只能比较同一文件的版本")
        old = self.read_object(left.get("after_sha256")) if other else self.read_object(left.get("before_sha256"))
        new = self.read_object(right.get("after_sha256"))
        old = old or b""
        new = new or b""
        try:
            old_text = old.decode("utf-8").splitlines(keepends=True)
            new_text = new.decode("utf-8").splitlines(keepends=True)
        except UnicodeDecodeError as exc:
            raise HistoryError("历史对象不是 UTF-8 文本，无法生成文本差异") from exc
        return "".join(difflib.unified_diff(
            old_text, new_text, fromfile=f"a/{left['path']}", tofile=f"b/{right['path']}"))

    def restore_content(self, version: str, path: str | None = None,
                        *, side: str = "after") -> tuple[dict[str, Any], str, bytes | None]:
        if side not in {"before", "after"}:
            raise HistoryError("restore side 只能是 before 或 after")
        record = self.get(version)
        if path and record["path"] != self.ensure_trackable(path):
            raise HistoryError("目标版本与 path 不匹配")
        exists_key = f"{side}_exists"
        sha_key = f"{side}_sha256"
        data = self.read_object(record.get(sha_key))
        if record.get(exists_key) != (data is not None):
            raise HistoryError("历史索引与对象存在性不一致")
        return record, record["path"], data


HistoryManager = VersionHistory

__all__ = ["HistoryError", "HistoryManager", "VersionHistory", "is_sensitive_path"]
