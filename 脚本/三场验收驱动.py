"""三场验收：通过模型预检后，按深圳、成都、杭州的顺序逐场执行。

供应商、地址、模型和凭据由 AgentTeam 的配置或进程环境提供，不从聊天记录取值。
跑法：.venv/Scripts/python.exe 脚本/三场验收驱动.py [case ...]
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "脚本" / "两城业务验收.py"
CASES = ("shenzhen", "chengdu", "hangzhou")


def preflight() -> str | None:
    """只发固定短句；不把服务商错误正文或凭据写进报告。"""
    async def probe() -> str | None:
        from wda.ai.client import get_ai

        ai = get_ai()
        try:
            if not ai.endpoint.api_key:
                return "未配置模型凭据"
            ok, note = await asyncio.wait_for(ai.health_check(), timeout=30)
            if ok:
                return None
            for code in ("401", "403", "429"):
                if code in note:
                    return f"模型服务返回 HTTP {code}"
            return "模型服务未通过连通性检查"
        except TimeoutError:
            return "模型预检超时"
        finally:
            await ai.aclose()

    sys.path.insert(0, str(ROOT))
    import warnings
    import logging

    disabled = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return asyncio.run(probe())
    finally:
        logging.disable(disabled)


def main() -> int:
    cases = sys.argv[1:] or list(CASES)
    if any(case not in CASES for case in cases) or len(cases) != len(set(cases)):
        raise SystemExit("城市须为 shenzhen、chengdu、hangzhou，且不能重复。")
    env = dict(os.environ)
    with tempfile.TemporaryDirectory(prefix="at-cityqa-preflight-") as temp:
        os.environ["WDA_STORAGE_ROOT"] = temp
        try:
            reason = preflight()
        finally:
            if "WDA_STORAGE_ROOT" in env:
                os.environ["WDA_STORAGE_ROOT"] = env["WDA_STORAGE_ROOT"]
            else:
                os.environ.pop("WDA_STORAGE_ROOT", None)
    if reason:
        print(f"模型预检未通过：{reason}。未启动城市任务。", flush=True)
        return 2
    results: list[tuple[str, int]] = []
    for case in cases:
        started = time.monotonic()
        proc = subprocess.run([sys.executable, str(SCRIPT), case], cwd=ROOT, env=env)
        results.append((case, proc.returncode))
        print(f"[driver] {case} exit={proc.returncode} "
              f"({time.monotonic() - started:.0f}s)", flush=True)
    print("RUN_RESULTS", json.dumps(results), flush=True)
    return 0 if all(code == 0 for _, code in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
