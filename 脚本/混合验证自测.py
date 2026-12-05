"""代码验证引擎增强自测；只测试引擎，不测试主流程或外部服务。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import os

os.environ.setdefault("WDA_SELFTEST", "1")  # 自测不拉 MCP 子进程
from wda.coding import CodingEngine  # noqa: E402
from wda.coding import verify as verify_rules  # noqa: E402


class Engine(CodingEngine):
    def __init__(self, root: Path, **kwargs):
        super().__init__(root, ai=None, authorize=lambda _action, _params: None, **kwargs)


def write(root: Path, name: str, text: str = "x = 1\n") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def new_engine(root: Path, executor=None) -> Engine:
    return Engine(root, executor=executor or (lambda _cmd, _cwd: (0, "ok")))


def detect(root: Path, touched: list[str]) -> tuple[Engine, list[str]]:
    engine = new_engine(root)
    engine.box.touched = touched
    return engine, engine._detect_verify_cmds()


async def verify(engine: Engine, commands: list[str], executor) -> tuple[bool, str]:
    engine._detect_verify_cmds = lambda: commands
    engine.executor = executor
    return await engine._verify()


async def main() -> None:
    total = 0
    failures: list[str] = []

    def check(name: str, condition: bool) -> None:
        nonlocal total
        total += 1
        if not condition:
            failures.append(name)

    with tempfile.TemporaryDirectory(prefix="wda-混合验证-") as td:
        root = Path(td)

        write(root, "main.py")
        write(root, "README.md", "说明\n")
        write(root, "资料.txt", "资源\n")
        engine, cmds = detect(root, ["main.py", "README.md", "资料.txt"])
        check("文档资源不打断 Python 语法验证", len(cmds) == 1 and "main.py" in cmds[0])
        check("普通文档不计入未覆盖源码", engine._verify_uncovered == [])

        write(root, "未知源码.xyz", "source\n")
        engine, cmds = detect(root, ["main.py", "未知源码.xyz"])
        check("未知源码不被当作文档",
              len(engine._verify_uncovered) == 1
              and engine._verify_uncovered[0].startswith("未知源码.xyz"))
        check("已有 Python 验证仍先生成", len(cmds) == 1 and "main.py" in cmds[0])

        write(root, "test_main.py", "def test_ok():\n    assert True\n")
        (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        write(root, "ui.ts", "const n: number = 1;\n")
        engine, cmds = detect(root, ["main.py", "ui.ts"])
        check("pytest 与无验证器 TS 同时检测",
              any("pytest" in cmd for cmd in cmds)
              and len(engine._verify_uncovered) == 1
              and engine._verify_uncovered[0].startswith("ui.ts"))
        calls: list[str] = []

        def pytest_only(cmd: str, _cwd: str):
            calls.append(cmd)
            return (0, "pytest ok")

        passed, output = await verify(engine, cmds, pytest_only)
        check("已执行 pytest 但未覆盖源码为 incomplete", not passed and engine.verify_status == "incomplete")
        check("未覆盖证据写入输出", "ui.ts" in output and calls)

        write(root, "build.ts", "const n: number = 1;\n")
        (root / "package.json").write_text('{"scripts":{"build":"tsc --noEmit"}}', encoding="utf-8")
        engine, cmds = detect(root, ["build.ts"])
        check("只使用明示 package build 脚本", cmds == ["npm run build --silent"])
        check("不自动使用 npx", all("npx" not in cmd for cmd in cmds))

        write(root, "typed.ts", "const n: number = 1;\n")
        write(root, "node_modules/typescript/bin/tsc", "#!/bin/sh\n")
        (root / "tsconfig.json").write_text("{}", encoding="utf-8")
        engine, cmds = detect(root, ["typed.ts"])
        check("优先使用项目本地 tsc", cmds == ["node ./node_modules/typescript/bin/tsc --noEmit"])
        check("本地 tsc 命令不含 npx", "npx" not in cmds[0])

        write(root, "lib.go", "package main\n")
        write(root, "lib.rs", "fn main() {}\n")
        (root / "go.mod").write_text("module example\n", encoding="utf-8")
        (root / "Cargo.toml").write_text("[package]\nname='example'\nversion='0.1.0'\nedition='2021'\n", encoding="utf-8")
        # 这两个断言验证的是项目策略，不应被当前机器是否安装 Go/Rust 影响。
        # 临时把工具探测置为可用，生产逻辑本身仍保持「工具不存在就不生成命令」。
        _have_tool = verify_rules.have_tool
        verify_rules.have_tool = lambda name, _root=None: (
            name in {"go", "cargo"} or _have_tool(name, _root)
        )
        try:
            engine, cmds = detect(root, ["lib.go", "lib.rs"])
        finally:
            verify_rules.have_tool = _have_tool
        check("Go 优先使用项目构建验证", "go build ./..." in cmds and "go test" not in " ".join(cmds))
        check("Rust 优先使用项目构建验证", "cargo check --quiet" in cmds and "cargo test" not in " ".join(cmds))

        engine = new_engine(root)
        engine.box.touched = ["main.py"]
        seen: list[str] = []

        def failed_command(cmd: str, _cwd: str):
            seen.append(cmd)
            return (7, "头部错误\n" + ("中间\n" * 1200) + "尾部错误证据")

        passed, output = await verify(engine, ["python -m pytest"], failed_command)
        check("失败保留真实退出码", not passed and "退出码 7" in output and engine.verify_status == "failed")
        check("失败保留尾部错误证据", "尾部错误证据" in output and "头部错误" not in output)
        check("验证命令实际执行", len(seen) == 1)

        engine = new_engine(root)
        engine.box.touched = ["main.py"]
        order: list[str] = []

        def mixed_failure(cmd: str, _cwd: str):
            order.append(cmd)
            if len(order) == 1:
                return (127, "command not found")
            return (3, "AssertionError: broken")

        passed, output = await verify(engine, ["missing-tool", "real-test"], mixed_failure)
        check("环境失败后继续其他验证", len(order) == 2 and "real-test" in output)
        check("failed 优先于 incomplete", not passed and engine.verify_status == "failed")

        engine = new_engine(root)
        engine.box.touched = ["main.py"]
        engine._verify_state = {"cmds": ["first", "second"], "index": 1, "outputs": [],
                                "environment_failed": False, "failed": False}
        cursor: list[str] = []

        def cursor_exec(cmd: str, _cwd: str):
            cursor.append(cmd)
            return (0, "ok")

        passed, _ = await verify(engine, ["should-not-replace"], cursor_exec)
        check("续跑游标不倒退", passed and cursor == ["second"])

        write(root, "README", "文档\n")
        write(root, "asset.bin", "资源\n")
        engine, cmds = detect(root, ["README", "asset.bin"])
        check("无后缀 README 分类为文档",
              cmds == [] and len(engine._verify_uncovered) == 1
              and engine._verify_uncovered[0].startswith("asset.bin"))

    if failures:
        print(f"混合验证引擎自测失败：{len(failures)}/{total}")
        for item in failures:
            print(f"- {item}")
        raise SystemExit(1)
    print(f"混合验证引擎自测通过：{total} 项；仅覆盖临时目录、真实文件和可控执行器")


if __name__ == "__main__":
    asyncio.run(main())
