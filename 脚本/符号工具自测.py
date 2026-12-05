#!/usr/bin/env python
"""symbols 工具离线自测：只读、边界、Python AST 和 JS/TS 正则定位。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.coding.tools import ToolBox, ToolCall  # noqa: E402
from wda.coding.workspace import Workspace  # noqa: E402


PYTHON = '''from typing import Any\n\n\nclass Service(Base):\n    def __init__(self, value: int) -> None:\n        self.value = value\n\n    async def fetch(self, key: str) -> str:\n        return key\n\n\ndef make_service(value: int = 1) -> Service:\n    return Service(value)\n\n\nasync def load() -> Any:\n    return None\n'''

JAVASCRIPT = '''// function fake() {}\nconst text = "class Fake {}";\nexport class Client extends Base {\n  constructor(url) { this.url = url; }\n  async request(path: string): Promise<Response> { return fetch(path); }\n  parse = (value: string) => value.trim();\n}\nexport function createClient(url: string) { return new Client(url); }\nexport const version = "1";\nexport { createClient as makeClient };\n'''


def check(name: str, condition: bool, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"FAIL {name}: {detail}")
    print(f"PASS {name}")


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="wda-symbols-") as td:
        root = Path(td)
        (root / "pkg").mkdir()
        (root / "pkg" / "service.py").write_text(PYTHON, encoding="utf-8")
        (root / "pkg" / "client.ts").write_text(JAVASCRIPT, encoding="utf-8")
        (root / "README.md").write_text("说明\n", encoding="utf-8")
        ws = Workspace(root)
        before_py = (root / "pkg" / "service.py").read_bytes()
        before_ts = (root / "pkg" / "client.ts").read_bytes()

        text, err = ws.symbols("pkg/service.py")
        check("Python AST 无错误", not err, err)
        check("Python 类/函数/方法和签名", all(item in text for item in (
            "pkg/service.py:4: [class] Service — class Service(Base)",
            "[method] Service.fetch — async def fetch(self, key: str) -> str",
            "[function] make_service — def make_service(value: int=1) -> Service",
        )), text)

        text, err = ws.symbols("pkg", glob="**/*.ts", query="client")
        check("JS/TS 符号和导出", not err and all(item in text for item in (
            "pkg/client.ts:3: [class] Client",
            "[method] Client.request",
            "[function] createClient",
        )), text + err)
        check("query 过滤", "Service" not in text and "Client" in text)

        text, err = ws.symbols("pkg/service.py", query="make", max_hits=1)
        check("query 与 max_hits", not err and "make_service" in text, text + err)
        check("路径越界被拒", ws.symbols("../service.py")[1] != "")
        text, err = ws.symbols("README.md")
        check("不支持类型错误清晰", not text and "不支持" in err, err)

        box = ToolBox(ws, authorize=lambda _action, _params: (_ for _ in ()).throw(
            AssertionError("symbols 不应触发授权")))
        result = await box.run(ToolCall("symbols", {"path": "pkg/service.py"}))
        check("ToolBox 派发只读 symbols", result.ok and "Service" in result.text, result.text)
        check("symbols 未改写文件",
              before_py == (root / "pkg" / "service.py").read_bytes()
              and before_ts == (root / "pkg" / "client.ts").read_bytes())
        bad = await box.run(ToolCall("symbols", {"path": "../service.py"}))
        check("ToolBox 返回越界错误", not bad.ok and "路径" in bad.text, bad.text)

    print("\n符号工具自测通过")


if __name__ == "__main__":
    asyncio.run(main())
