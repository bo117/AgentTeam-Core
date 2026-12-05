"""Visible user documents in a project space."""
from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
from typing import Iterator


def space_file(root: Path, rel: str) -> Path | None:
    """Resolve a document for listing, downloading or searching, including old index entries."""
    path = Path(rel)
    if (path.is_absolute() or PureWindowsPath(rel).drive or not path.parts
            or any(part.startswith(".") for part in path.parts)):
        return None
    try:
        target = (root / path).resolve()
        parts = target.relative_to(root.resolve()).parts
        if any(part.startswith(".") for part in parts) or not target.is_file():
            return None
    except (ValueError, OSError, RuntimeError):
        return None
    return target


def space_files(root: Path) -> Iterator[Path]:
    for parent, dirs, names in os.walk(root):
        dirs[:] = [name for name in dirs if not name.startswith(".")]
        for name in names:
            candidate = Path(parent) / name
            if space_file(root, candidate.relative_to(root).as_posix()) is not None:
                yield candidate


def publish_document(temporary: Path, name: str) -> Path:
    """Publish the completed file in its own directory, reserving a unique final name."""
    base = temporary.with_name(name)
    target = base
    suffix = 1
    while True:
        try:
            target.touch(exist_ok=False)
            break
        except FileExistsError:
            target = base.with_name(f"{base.stem}-{suffix}{base.suffix}")
            suffix += 1
    try:
        os.replace(temporary, target)
    except OSError:
        target.unlink(missing_ok=True)
        raise
    return target
