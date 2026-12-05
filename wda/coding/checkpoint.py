"""代码任务检查点的本地、原子存储。"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .workspace import Workspace


CHECKPOINT_SCHEMA = 1
CHECKPOINT_DIR = "代码任务"
MAX_CHECKPOINT_BYTES = 8 * 1024 * 1024

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = os.path.normcase(str(path))
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


class CheckpointStore:
    """按工作区和 owner 隔离保存代码任务状态。"""

    def __init__(self, ws: Workspace, owner: str) -> None:
        if not isinstance(owner, str) or not owner:
            raise ValueError("owner 不能为空")
        self.ws = ws
        self.owner = owner
        digest = hashlib.sha256(owner.encode("utf-8")).hexdigest()
        self.path = Path(ws.root) / ".workbuddy" / CHECKPOINT_DIR / f"{digest}.json"
        self._lock = _lock_for(self.path)

    def save(self, data: dict) -> None:
        """原子保存检查点；不存在删除接口，放弃任务请保存 cancelled 状态。"""
        if not isinstance(data, dict):
            raise ValueError("checkpoint state 必须是 dict")

        payload = {
            "schema": CHECKPOINT_SCHEMA,
            "root": str(self.ws.root),
            "owner": self.owner,
            "state": data,
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_CHECKPOINT_BYTES:
            raise ValueError(f"checkpoint 文件超过大小上限 {MAX_CHECKPOINT_BYTES}B")

        with self._lock:
            target, parent = self._checked_paths(create_dirs=True)
            fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(parent))
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw)
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                target, _ = self._checked_paths(create_dirs=False)
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    tmp.unlink()

    def delete(self) -> bool:
        """删除此 owner 在当前工作区的检查点，不触碰工作区其他文件。"""
        with self._lock:
            target, _ = self._checked_paths(create_dirs=False)
            if not target.exists():
                return False
            target.unlink()
            return True

    def load(self) -> dict | None:
        """读取并严格校验检查点；缺少目标文件时返回 None。"""
        with self._lock:
            target, _ = self._checked_paths(create_dirs=False)
            if not target.exists():
                return None
            if self.ws.is_reparse(target):
                raise ValueError(f"拒绝重解析检查点文件：{target}")

            size = target.stat().st_size
            if size > MAX_CHECKPOINT_BYTES:
                raise ValueError(f"checkpoint 文件超过大小上限 {MAX_CHECKPOINT_BYTES}B")
            with target.open("rb") as fh:
                raw = fh.read(MAX_CHECKPOINT_BYTES + 1)
            if len(raw) > MAX_CHECKPOINT_BYTES:
                raise ValueError(f"checkpoint 文件超过大小上限 {MAX_CHECKPOINT_BYTES}B")

            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("checkpoint JSON 无效") from exc
            if type(payload) is not dict:
                raise ValueError("checkpoint JSON 根必须是 dict")
            if set(payload) != {"schema", "root", "owner", "state"}:
                raise ValueError("checkpoint envelope 字段错误")
            if type(payload["schema"]) is not int or payload["schema"] != CHECKPOINT_SCHEMA:
                raise ValueError("checkpoint schema 错误")
            if type(payload["root"]) is not str or payload["root"] != str(self.ws.root):
                raise ValueError("checkpoint root 不匹配")
            if type(payload["owner"]) is not str or payload["owner"] != self.owner:
                raise ValueError("checkpoint owner 不匹配")
            if type(payload["state"]) is not dict:
                raise ValueError("checkpoint state 必须是 dict")
            return payload["state"]

    def _checked_paths(self, *, create_dirs: bool) -> tuple[Path, Path]:
        root = Path(self.ws.root)
        if self.ws.is_reparse(root):
            raise ValueError(f"工作区是重解析路径：{root}")

        workbuddy = root / ".workbuddy"
        task_dir = workbuddy / CHECKPOINT_DIR
        if create_dirs:
            self._ensure_dir(workbuddy)
            self._ensure_dir(task_dir)
        else:
            for directory in (workbuddy, task_dir):
                if directory.exists() and self.ws.is_reparse(directory):
                    raise ValueError(f"拒绝重解析检查点目录：{directory}")
                if directory.exists() and not directory.is_dir():
                    raise OSError(f"检查点路径不是目录：{directory}")

        target = task_dir / self.path.name
        for component in (workbuddy, task_dir, target):
            if component.exists() and self.ws.is_reparse(component):
                raise ValueError(f"拒绝重解析检查点路径：{component}")
        if target.exists() and not target.is_file():
            raise OSError(f"检查点目标不是文件：{target}")

        try:
            target.resolve(strict=False).relative_to(root.resolve(strict=False))
        except ValueError as exc:
            raise ValueError("checkpoint 路径跑出工作区") from exc
        return target, task_dir

    def _ensure_dir(self, directory: Path) -> None:
        if directory.exists() and self.ws.is_reparse(directory):
            raise ValueError(f"拒绝重解析检查点目录：{directory}")
        directory.mkdir(exist_ok=True)
        if self.ws.is_reparse(directory):
            raise ValueError(f"检查点目录变成重解析路径：{directory}")


__all__ = ["CHECKPOINT_DIR", "CHECKPOINT_SCHEMA", "MAX_CHECKPOINT_BYTES", "CheckpointStore"]
