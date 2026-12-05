from __future__ import annotations

import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import wda.device_skills as device_skills
import wda.employee_catalog as catalog
from wda.preamble import employee_block
from wda.toolkit import _employee_tool_policy


class EmployeeCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="员工身份库-")
        self.old_file = device_skills.EMPLOYEE_FILE
        device_skills.EMPLOYEE_FILE = Path(self.temp.name) / "数字员工.json"

    def tearDown(self) -> None:
        device_skills.EMPLOYEE_FILE = self.old_file
        self.temp.cleanup()

    def test_catalog_has_1500_unique_complete_identities(self) -> None:
        data = catalog._load()
        self.assertEqual(1500, data["count"])
        self.assertEqual(1500, len(data["items"]))
        self.assertEqual(1500, len({row["id"] for row in data["items"]}))
        self.assertEqual(1500, len({row["name"] for row in data["items"]}))
        self.assertEqual({"info", "data", "doc", "code", "desktop", "dispatch"},
                         {row["domain"] for row in data["items"]})
        self.assertEqual(250, set(Counter(row["domain"] for row in data["items"]).values()).pop())
        self.assertEqual(10, len({row["scenario"] for row in data["items"]}))
        for row in data["items"]:
            self.assertLessEqual(len(row["id"]), 64)
            self.assertTrue(row["system_prompt"])
            self.assertLessEqual(len(row["skill_ids"]), 6)
            self.assertGreaterEqual(len(row["workflow"]), 5)
            self.assertGreaterEqual(len(row["quality_checks"]), 6)
            self.assertLess(len(row["system_prompt"]), device_skills.MAX_EMPLOYEE_PROMPT)
            self.assertIn(row["deliverables"], row["system_prompt"])
            self.assertIn(row["tool_policy"], device_skills.DEFAULT_TOOL_POLICIES)
            self.assertFalse(any(tool.startswith("mcp__") for tool in row["plugin_ids"]))

    def test_catalog_skills_exist_in_bundle(self) -> None:
        installed = device_skills.get_skills()
        for row in catalog._load()["items"]:
            for skill_id in row["skill_ids"]:
                self.assertIsNotNone(installed.get(skill_id), (row["id"], skill_id))

    def test_search_filter_and_pagination(self) -> None:
        result = catalog.search(query="网络安全 金融", page_size=36)
        self.assertEqual(1, result["total"])
        self.assertIn("网络安全专家", result["items"][0]["name"])
        self.assertEqual("金融", result["items"][0]["scenario"])
        page = catalog.search(domain="code", page=2, page_size=36)
        self.assertEqual(250, page["total"])
        self.assertEqual(2, page["page"])
        self.assertEqual(7, page["pages"])
        self.assertNotEqual(page["items"][0]["id"], catalog.search(domain="code", page=1, page_size=36)["items"][0]["id"])
        by_skill = catalog.search(query="端口排查", page_size=60)
        self.assertGreater(by_skill["total"], 0)
        self.assertTrue(any("端口排查" in row["skill_ids"] for row in by_skill["items"]))

    def test_search_is_fast_and_unknown_preset_is_rejected(self) -> None:
        started = time.perf_counter()
        result = catalog.search(query="专家", page_size=60)
        elapsed = time.perf_counter() - started
        self.assertEqual(60, len(result["items"]))
        self.assertLess(elapsed, 0.5)
        self.assertIsNone(catalog.get_preset("missing"))
        self.assertEqual("not_found", device_skills.import_employee_preset("missing")["code"])

    def test_import_copies_prompt_skills_plugins_without_mcp(self) -> None:
        preset = catalog.get_preset("p_code_09_01")
        result = device_skills.import_employee_preset(preset["id"])
        self.assertTrue(result["ok"], result)
        context = device_skills.employee_context(preset["id"])
        self.assertEqual(preset["name"], context["name"])
        self.assertEqual(preset["system_prompt"], context["system_prompt"])
        self.assertIn("工作流程", context["system_prompt"])
        self.assertIn("工具失败时先诊断再换路径", context["system_prompt"])
        self.assertIn("交付自检", context["system_prompt"])
        self.assertEqual(preset["quality_checks"], context["quality_checks"])
        self.assertEqual(preset["deliverables"], context["deliverables"])
        self.assertIn("工作流程", employee_block(preset["id"]))
        self.assertIn("交付自检", employee_block(preset["id"]))
        self.assertEqual(preset["skill_ids"], context["skill_ids"])
        self.assertEqual(preset["plugin_ids"], context["plugin_ids"])
        self.assertEqual([], context["mcp_tools"])
        self.assertEqual("coding", context["tool_policy"])
        self.assertIn(preset["system_prompt"], employee_block(preset["id"]))
        policy_name, local, mcp = _employee_tool_policy(preset["id"])
        self.assertEqual(preset["name"], policy_name)
        self.assertIsNotNone(local)
        self.assertEqual(set(), mcp)
        duplicate = device_skills.import_employee_preset(preset["id"])
        self.assertFalse(duplicate["ok"])
        self.assertEqual("exists", duplicate["code"])

    def test_imported_identity_can_be_disabled_and_edited(self) -> None:
        preset = catalog.get_preset("p_data_01_10")
        self.assertTrue(device_skills.import_employee_preset(preset["id"])["ok"])
        edited = device_skills.update_employee(preset["id"], {"duty": "自定义职责"})
        self.assertTrue(edited["ok"], edited)
        self.assertEqual("自定义职责", device_skills.employee_context(preset["id"])["duty"])
        self.assertTrue(device_skills.set_employee_enabled(preset["id"], False)["ok"])
        self.assertIsNone(device_skills.employee_context(preset["id"]))

    def test_prompt_and_plugin_validation(self) -> None:
        base = {
            "id": "bad_preset_shape", "name": "测试", "role": "测试", "duty": "测试",
            "tool_policy": "command", "skill_ids": [], "mcp_tools": [],
        }
        too_long = dict(base, system_prompt="x" * (device_skills.MAX_EMPLOYEE_PROMPT + 1))
        self.assertEqual("invalid", device_skills.create_employee(too_long)["code"])
        too_many = dict(base, id="too_many_plugins", plugin_ids=[f"skill.x{i}" for i in range(25)])
        self.assertEqual("invalid", device_skills.create_employee(too_many)["code"])
        too_many_steps = dict(base, id="too_many_steps", workflow=[f"step{i}" for i in range(13)])
        self.assertEqual("invalid", device_skills.create_employee(too_many_steps)["code"])


if __name__ == "__main__":
    unittest.main()
