#!/usr/bin/env python
"""CheckpointStore 离线自测。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wda.coding.checkpoint import (  # noqa: E402
    CHECKPOINT_SCHEMA,
    MAX_CHECKPOINT_BYTES,
    CheckpointStore,
)
from wda.coding.workspace import Workspace  # noqa: E402


class CheckpointStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="checkpoint-")
        self.root = Path(self.temp_dir.name)
        self.ws = Workspace(self.root)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_roundtrip_and_fixed_envelope(self) -> None:
        store = CheckpointStore(self.ws, "owner-a")
        state = {"step": "coding", "cancelled": False}
        store.save(state)

        self.assertEqual(store.load(), state)
        payload = json.loads(store.path.read_text(encoding="utf-8"))
        self.assertEqual(set(payload), {"schema", "root", "owner", "state"})
        self.assertEqual(payload["schema"], CHECKPOINT_SCHEMA)
        self.assertEqual(payload["root"], str(self.root.resolve()))
        self.assertEqual(payload["owner"], "owner-a")
        self.assertEqual(payload["state"], state)

        with self.assertRaises(ValueError):
            CheckpointStore(self.ws, "").save({})

    def test_root_and_owner_mismatch(self) -> None:
        store = CheckpointStore(self.ws, "owner-a")
        store.save({"value": 1})

        payload = json.loads(store.path.read_text(encoding="utf-8"))
        payload["owner"] = "owner-b"
        store.path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(ValueError):
            store.load()

        other_root = Path(self.temp_dir.name) / "other"
        other_root.mkdir()
        other_store = CheckpointStore(Workspace(other_root), "owner-a")
        other_store.path.parent.mkdir(parents=True)
        other_store.path.write_text(json.dumps({
            "schema": 1,
            "root": str(self.root.resolve()),
            "owner": "owner-a",
            "state": {},
        }), encoding="utf-8")
        with self.assertRaises(ValueError):
            other_store.load()

    def test_bad_json_and_oversize(self) -> None:
        store = CheckpointStore(self.ws, "owner-a")
        store.path.parent.mkdir(parents=True)
        store.path.write_bytes(b"not json")
        with self.assertRaises(ValueError):
            store.load()

        store.path.write_bytes(b"x" * (MAX_CHECKPOINT_BYTES + 1))
        with self.assertRaises(ValueError):
            store.load()
        with self.assertRaises(ValueError):
            store.save({"blob": "x" * MAX_CHECKPOINT_BYTES})

    def test_replace_failure_keeps_old_file(self) -> None:
        store = CheckpointStore(self.ws, "owner-a")
        store.save({"version": 1})
        old = store.path.read_bytes()

        with patch("wda.coding.checkpoint.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                store.save({"version": 2})
        self.assertEqual(store.path.read_bytes(), old)
        self.assertEqual(store.load(), {"version": 1})

    def test_reparse_path_rejected(self) -> None:
        store = CheckpointStore(self.ws, "owner-a")
        original = self.ws.is_reparse

        def mocked(path: Path) -> bool:
            return path.name == ".workbuddy" or original(path)

        with patch.object(self.ws, "is_reparse", side_effect=mocked):
            with self.assertRaises(ValueError):
                store.save({"value": 1})

    def test_same_owner_stable_and_different_owner_isolated(self) -> None:
        first = CheckpointStore(self.ws, "owner-a")
        same = CheckpointStore(self.ws, "owner-a")
        other = CheckpointStore(self.ws, "owner-b")

        self.assertEqual(first.path, same.path)
        self.assertNotEqual(first.path, other.path)
        first.save({"owner": "a"})
        self.assertEqual(same.load(), {"owner": "a"})
        self.assertIsNone(other.load())
        other.save({"owner": "b"})
        self.assertEqual(first.load(), {"owner": "a"})
        self.assertEqual(other.load(), {"owner": "b"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
