"""配置与启动链回归自测；只使用临时目录，不触碰用户配置和外部服务。"""
from __future__ import annotations

import ast
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml

from wda import config


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="wda-config-test-") as temp:
        root = Path(temp)
        path = root / "配置.yaml"
        original = "ai:\n  provider: deepseek\n  api_key: ''\n"
        path.write_text(original, encoding="utf-8")

        with patch.object(config, "config_path", return_value=path):
            ok, _ = config.save_config({"ai": {"timeout": 0}})
            check(not ok and path.read_text(encoding="utf-8") == original, "范围错误应保持原文件")

            path.write_text("- 非字典 YAML\n", encoding="utf-8")
            before = path.read_bytes()
            ok, _ = config.save_config({"ai": {"model": "x"}})
            check(not ok and path.read_bytes() == before, "非法顶层 YAML 应保持原文件")

            path.write_text(original, encoding="utf-8")
            before = path.read_bytes()
            with patch.object(config, "_atomic_write", side_effect=[None, OSError("replace failed")]):
                ok, note = config.save_config({"ai": {"model": "x"}})
            check(not ok and "密钥" not in note and path.read_bytes() == before, "替换失败应保持原文件且不泄露密钥")

            with patch.dict(os.environ, {
                "AI_PROVIDER": "deepseek",
                "DEEPSEEK_API_KEY": "deep-key",
                "SENSENOVA_API_KEY": "sense-key",
            }, clear=False):
                cfg = config.AppConfig.model_validate({"ai": {"provider": "deepseek"}})
                check(cfg.ai.api_key == "deep-key", "最终 provider 应使用对应专属环境变量")
                check(config.config_env_override("api_key") == "DEEPSEEK_API_KEY", "覆盖提示应与实际优先级一致")

            with patch.dict(os.environ, {
                "AI_PROVIDER": "sensenova",
                "DEEPSEEK_API_KEY": "deep-key",
                "SENSENOVA_API_KEY": "sense-key",
            }, clear=False):
                cfg = config.AppConfig.model_validate({"ai": {"provider": "sensenova"}})
                check(cfg.ai.api_key == "sense-key", "切换 provider 后不得串用旧供应商密钥")

            defaults = config.AppConfig.model_validate({})
            check(defaults.ai.provider == "deepseek", "缺省 provider 应使用配置默认值")
            check(defaults.wxauto.backend == "auto" and defaults.wxauto.poll_interval >= 0.5, "缺省微信配置未生效")

            for bad in (
                {"web": {"port": 70000}},
                {"wxauto": {"poll_interval": 0.1}},
                {"office": {"max_rows": 0}},
            ):
                try:
                    config.AppConfig.model_validate(bad, context={"apply_env": False})
                except Exception:
                    pass
                else:
                    raise AssertionError(f"范围错误未拒绝：{bad}")

            check(config._anchor_path("数据/工作区").is_absolute(), "相对路径必须锚定项目根")
            check(config._anchor_path("D:/临时数据").as_posix().startswith("D:/"), "绝对路径不应受 cwd 影响")

    startup = Path(__file__).resolve().parents[1] / "启动.py"
    tree = ast.parse(startup.read_text(encoding="utf-8"))
    source = startup.read_text(encoding="utf-8")
    check("from wda.config import config_path" in source, "providers 分支必须导入 config_path")
    check("from wda.app import run_agent" in source, "启动入口必须导入 run_agent")
    check(any(isinstance(node, ast.FunctionDef) and node.name == "_handoff" for node in tree.body), "缺少解释器交接分支")
    check("WDA_PYTHON" in source and "不覆盖已有项目 .venv" in source, "缺少运行时解释器覆盖保护")
    # 防回退（2026-10-11）：pythonw 启动曾被误判为「不在运行环境」而 handoff 到
    # 控制台版 python.exe —— 那个控制台窗口就是用户看到的黑框。判定必须同时认两种外壳。
    check(
        any(isinstance(node, ast.FunctionDef) and node.name == "_runtime_variants" for node in tree.body),
        "缺少 _runtime_variants：运行时判定必须同时认 python.exe 与 pythonw.exe",
    )
    check('"pythonw.exe"' in source, "运行时判定必须包含 pythonw.exe（黑框修复，勿回退）")
    check("CREATE_NO_WINDOW" in source, "handoff 在无控制台环境下必须无窗口执行（黑框修复，勿回退）")
    print("配置自测通过：非法保存、原子替换失败、环境变量优先级、缺省配置、范围、路径、启动分支")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
