# -*- coding: utf-8 -*-
"""数字员工可持久化模板后端隔离自测。

所有写入都指向 TemporaryDirectory，不触碰项目真实数据。
"""
from __future__ import annotations

import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import wda.device_skills as device_skills


class FakeSkill:
    def __init__(self, skill_id: str) -> None:
        self.title = skill_id


class FakeSkillStore:
    def get(self, skill_id: str):
        return FakeSkill(skill_id) if skill_id.startswith("installed_") else None


class EmployeeTemplateTests(TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="数字员工模板-")
        self.employee_file = Path(self.temp_dir.name) / "数字员工.json"
        self.employee_file_old = device_skills.EMPLOYEE_FILE
        self.get_skills_patch = patch.object(device_skills, "get_skills", return_value=FakeSkillStore())
        self.get_skills_patch.start()
        device_skills.EMPLOYEE_FILE = self.employee_file

    def tearDown(self) -> None:
        device_skills.EMPLOYEE_FILE = self.employee_file_old
        self.get_skills_patch.stop()
        self.temp_dir.cleanup()

    def test_defaults_and_legacy_json(self) -> None:
        snapshot = device_skills.employee_snapshot()
        self.assertTrue(snapshot["ok"])
        self.assertEqual(6, len(snapshot["items"]))

        self.employee_file.write_text(json.dumps({
            "version": 1,
            "max_skills": 6,
            "items": [{
                "id": "code_engineer",
                "tool_policy": "coding",
                "skill_ids": ["installed_legacy"],
            }],
        }), encoding="utf-8")
        context = device_skills.employee_context("code_engineer")
        self.assertIsNotNone(context)
        self.assertEqual(["installed_legacy"], context["skill_ids"])
        self.assertEqual(6, len(device_skills.employee_snapshot()["items"]))

    def test_create_copy_edit_enable_disable_and_delete(self) -> None:
        created = device_skills.create_employee({
            "id": "qa_worker",
            "name": "测试员工",
            "role": "测试岗位",
            "duty": "执行隔离测试",
            "tool_policy": "command",
            "skill_ids": [],
            "mcp_tools": ["mcp__现场__read_status"],
        })
        self.assertTrue(created["ok"], created)
        self.assertEqual("测试员工", device_skills.employee_context("qa_worker")["name"])

        edited = device_skills.update_employee("qa_worker", {"duty": "更新后的职责"})
        self.assertTrue(edited["ok"], edited)
        self.assertEqual("更新后的职责", device_skills.employee_context("qa_worker")["duty"])

        disabled = device_skills.set_employee_enabled("qa_worker", False)
        self.assertTrue(disabled["ok"], disabled)
        row = next(item for item in disabled["employees"]["items"] if item["id"] == "qa_worker")
        self.assertEqual("disabled", row["status"])
        self.assertIsNone(device_skills.employee_context("qa_worker"))

        copied = device_skills.copy_employee("code_engineer", {
            "id": "code_copy",
            "name": "代码副本",
        })
        self.assertTrue(copied["ok"], copied)
        self.assertFalse(copied["employee"]["builtin"])

        enabled = device_skills.set_employee_enabled("qa_worker", True)
        self.assertTrue(enabled["ok"], enabled)
        self.assertIsNotNone(device_skills.employee_context("qa_worker"))

        self.assertEqual("not_found", device_skills.set_employee_enabled("missing_worker", True)["code"])

    def test_policy_mcp_and_skill_validation(self) -> None:
        base = {
            "id": "invalid_worker",
            "name": "无效员工",
            "role": "测试",
            "duty": "测试",
            "tool_policy": "not-a-policy",
            "skill_ids": [],
            "mcp_tools": ["not-qualified"],
        }
        invalid = device_skills.create_employee(base)
        self.assertEqual("invalid", invalid["code"])
        self.assertFalse(self.employee_file.exists())

        too_many = dict(base)
        too_many.update({
            "id": "too_many",
            "tool_policy": "command",
            "mcp_tools": [],
            "skill_ids": [f"installed_{i}" for i in range(7)],
        })
        self.assertEqual("invalid", device_skills.create_employee(too_many)["code"])
        self.assertFalse(self.employee_file.exists())

    def test_corrupt_config_is_fail_closed_and_not_overwritten(self) -> None:
        self.employee_file.write_text("{not-json", encoding="utf-8")
        before = self.employee_file.read_bytes()
        snapshot = device_skills.employee_snapshot()
        self.assertFalse(snapshot["ok"])
        self.assertEqual("corrupt", snapshot["code"])
        self.assertIsNone(device_skills.employee_context("code_engineer"))
        result = device_skills.create_employee({
            "id": "safe_worker",
            "name": "安全员工",
            "role": "测试",
            "duty": "测试",
            "tool_policy": "command",
            "skill_ids": [],
            "mcp_tools": [],
        })
        self.assertEqual("corrupt", result["code"])
        self.assertEqual(before, self.employee_file.read_bytes())

    def test_concurrent_create_does_not_lose_updates(self) -> None:
        def create(index: int) -> dict:
            return device_skills.create_employee({
                "id": f"worker_{index}",
                "name": f"并发员工{index}",
                "role": "测试",
                "duty": "测试并发持久化",
                "tool_policy": "command",
                "skill_ids": [],
                "mcp_tools": [],
            })

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(create, range(16)))
        self.assertTrue(all(result["ok"] for result in results), results)
        ids = {item["id"] for item in device_skills.employee_snapshot()["items"]}
        self.assertTrue({f"worker_{i}" for i in range(16)}.issubset(ids))


if __name__ == "__main__":
    main()
