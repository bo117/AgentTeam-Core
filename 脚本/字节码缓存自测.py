"""改动文件后必须清除旧字节码，避免同秒同大小修改被 pytest 误验。"""

from __future__ import annotations

import py_compile
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.coding.engine import CodingEngine
from wda.coding.workspace import Workspace

with tempfile.TemporaryDirectory(prefix="agentteam-pycache-") as tmp:
    root = Path(tmp)
    module = root / "m.py"
    module.write_text("x = 1\n", encoding="utf-8")
    py_compile.compile(str(module), doraise=True)
    cached = list((root / "__pycache__").glob("m.*.pyc"))
    assert cached, "没有生成测试字节码"
    module.write_text("x = 2\n", encoding="utf-8")
    engine = object.__new__(CodingEngine)
    engine.ws = Workspace(root)
    engine.box = SimpleNamespace(touched=["m.py"])
    engine._invalidate_bytecode()
    assert not list((root / "__pycache__").glob("m.*.pyc")), "旧字节码未清除"
    result = subprocess.run([sys.executable, "-B", "-c", "import m; print(m.x)"], cwd=root, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "2", result.stdout
print("PASS 同秒同大小修改不使用旧字节码 4/4")
