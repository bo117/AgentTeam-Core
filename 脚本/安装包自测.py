from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "脚本" / "制作安装包.py"
spec = importlib.util.spec_from_file_location("agentteam_installer", SCRIPT)
installer = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(installer)


class InstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="AgentTeam安装包-")
        self.root = Path(self.temp.name)
        self.payload = self.root / "payload"
        self.payload.mkdir()
        (self.payload / "AgentTeam.exe").write_bytes(b"test-exe")
        (self.payload / "_internal").mkdir()
        (self.payload / "_internal" / "python312.dll").write_bytes(b"test-dll")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_install_copies_payload_and_metadata(self) -> None:
        target = self.root / "D" / "AgentTeam"
        with patch.object(installer, "payload_dir", return_value=self.payload), patch.object(installer, "app_is_running", return_value=False):
            metadata = installer.install(target, test=True)
        self.assertEqual("0.7.3", metadata["version"])
        self.assertEqual(str(target), metadata["install_dir"])
        self.assertTrue((target / "AgentTeam.exe").is_file())
        self.assertTrue((target / "_internal" / "python312.dll").is_file())
        self.assertTrue((target / "协议" / "用户协议.txt").is_file())
        self.assertTrue((target / "协议" / "隐私政策.txt").is_file())
        self.assertEqual(installer.VERSION, json.loads((target / "install.json").read_text(encoding="utf-8"))["version"])

    def test_shortcut_options_are_recorded(self) -> None:
        target = self.root / "AgentTeam"
        with patch.object(installer, "payload_dir", return_value=self.payload), patch.object(installer, "app_is_running", return_value=False):
            metadata = installer.install(target, test=True, desktop_shortcut=False, start_menu_shortcut=True)
        self.assertFalse(metadata["desktop_shortcut"])
        self.assertTrue(metadata["start_menu_shortcut"])
        saved = json.loads((target / "install.json").read_text(encoding="utf-8"))
        self.assertFalse(saved["desktop_shortcut"])
        self.assertTrue(saved["start_menu_shortcut"])

    def test_install_dir_validation_rejects_drive_root(self) -> None:
        valid, detail = installer.validate_install_dir(Path("D:/"))
        self.assertFalse(valid)
        self.assertIn("根目录", detail)

    def test_upgrade_preserves_user_config(self) -> None:
        target = self.root / "AgentTeam"
        config = target / "配置" / "配置.yaml"
        config.parent.mkdir(parents=True)
        config.write_text("ai:\n  api_key: keep-me\n", encoding="utf-8")
        with patch.object(installer, "payload_dir", return_value=self.payload), patch.object(installer, "app_is_running", return_value=False):
            installer.install(target, test=True)
        self.assertIn("keep-me", config.read_text(encoding="utf-8"))

    def test_running_app_blocks_install(self) -> None:
        with patch.object(installer, "payload_dir", return_value=self.payload), patch.object(installer, "app_is_running", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "正在运行"):
                installer.install(self.root / "AgentTeam", test=True)

    def test_uninstall_removes_program_and_keeps_user_data(self) -> None:
        target = self.root / "AgentTeam"
        with patch.object(installer, "payload_dir", return_value=self.payload), patch.object(installer, "app_is_running", return_value=False):
            installer.install(target, test=True)
            config = target / "配置" / "配置.yaml"
            data = target / "数据" / "会话.json"
            config.parent.mkdir()
            data.parent.mkdir()
            config.write_text("ai: {}\n", encoding="utf-8")
            data.write_text('{"draft": "keep"}', encoding="utf-8")
            installer.uninstall(target, test=True)
        self.assertFalse((target / "AgentTeam.exe").exists())
        self.assertFalse((target / "_internal").exists())
        self.assertFalse((target / "install.json").exists())
        self.assertEqual("ai: {}\n", config.read_text(encoding="utf-8"))
        self.assertEqual({"draft": "keep"}, json.loads(data.read_text(encoding="utf-8")))

    def test_default_prefers_d_drive(self) -> None:
        if not Path("D:/").exists():
            self.skipTest("没有D盘")
        usage = namedtuple("usage", "total used free")(10 * 1024 ** 3, 0, 10 * 1024 ** 3)
        with patch.object(installer.shutil, "disk_usage", return_value=usage):
            self.assertEqual(Path("D:/AgentTeam"), installer.default_install_dir())


if __name__ == "__main__":
    unittest.main()
