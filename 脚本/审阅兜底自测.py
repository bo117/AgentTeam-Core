"""审阅兜底的确定性自测（不调模型、不联网）。

覆盖 2026-11-30 成都那一场的真实故障：独立审阅被 max_tokens 截断后，
整批被判失败、主管拿不到终态。这里核对「审阅不可用」时的兜底判定
既不静默放行，也不把能核对的东西打回去。

跑法：.venv/Scripts/python.exe 脚本/审阅兜底自测.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda.plugins.subagent import (  # noqa: E402
    SubTask,
    SubTaskResult,
    _fallback_verdicts,
    _judge_criterion,
)

FAILS: list[str] = []
CHECKS = 0


def check(name: str, got, want) -> None:
    global CHECKS
    CHECKS += 1
    if got != want:
        FAILS.append(f"{name}：期望 {want!r}，实际 {got!r}")


def make(path: Path, *, report: str = "已完成。", acceptance=None,
         ok: bool = True, tools_ok=("write_file",), artifacts=None) -> SubTask:
    steps = [{"kind": "tool_end", "name": name, "ok": True} for name in tools_ok]
    return SubTask(
        goal="测试板块", board="doc", batch="b1", acceptance=list(acceptance or []),
        report=report, ok=ok,
        artifacts=list(artifacts if artifacts is not None else [{
            "path": str(path), "operation": "write", "verified": True,
            "json_valid": True, "bytes": path.stat().st_size if path.exists() else 0,
        }]),
        result=SubTaskResult(ok=ok, status="done", steps=steps, text=report),
        error="" if ok else "超时",
    )


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        brief = root / "brief.json"
        brief.write_text(json.dumps({"city": "杭州", "ordered": 220, "shipped": 174,
                                     "backlog": 46}), encoding="utf-8")

        # 1. JSON 结构 + 数字都有据 → 通过
        task = make(brief, acceptance=["产物是纯 JSON 文件", "总缺口 46 写进产物"])
        _, why = _judge_criterion("产物是纯 JSON 文件", task, _blob(task))
        check("JSON 条有据", (True, why), (True, "写入回执 json_valid=true"))
        verdicts = _fallback_verdicts([task], {}, "AIError: 截断")
        check("有据板块通过", verdicts["doc"].passed, True)
        check("有据来源", verdicts["doc"].source, "server")

        # 2. 数字没有证据 → 不通过（有反证）
        task2 = make(brief, acceptance=["总缺口 99 写进产物"])
        verdicts = _fallback_verdicts([task2], {}, "AIError: 截断")
        check("无据数字不通过", verdicts["doc"].passed, False)
        check("无据数字来源", verdicts["doc"].source, "server")

        # 3. 边界：声称只新建一份，实际两份 → 不通过
        other = root / "extra.json"
        other.write_text("{}", encoding="utf-8")
        task3 = make(brief, acceptance=["只新建 brief.json 一份，不覆盖其它"],
                     artifacts=[
                         {"path": str(brief), "operation": "write", "verified": True,
                          "json_valid": True, "bytes": brief.stat().st_size},
                         {"path": str(other), "operation": "write", "verified": True,
                          "json_valid": True, "bytes": 2},
                     ])
        verdicts = _fallback_verdicts([task3], {}, "AIError: 截断")
        check("越界写两份不通过", verdicts["doc"].passed, False)

        # 4. 判不了的条目 → server-incomplete，且不算通过
        task4 = make(brief, acceptance=["解释为什么优先 B 库，讲清楚取舍"])
        verdicts = _fallback_verdicts([task4], {}, "AIError: 截断")
        check("判不了不通过", verdicts["doc"].passed, False)
        check("判不了标注", verdicts["doc"].source, "server-incomplete")
        check("判不了留痕", "没有可自动核对" in verdicts["doc"].must_fix, True)

        # 5. 本轮没跑成 → failed，不冒充审阅
        task5 = make(brief, ok=False, acceptance=["x"])
        verdicts = _fallback_verdicts([task5], {}, "AIError: 截断")
        check("没跑成来源", verdicts["doc"].source, "failed")

        # 6. 声称的产物不在磁盘 → 服务端否决
        ghost = root / "ghost.json"
        task6 = make(brief, acceptance=[], artifacts=[{
            "path": str(ghost), "operation": "write", "verified": True,
            "json_valid": True, "bytes": 10}])
        verdicts = _fallback_verdicts([task6], {}, "AIError: 截断")
        check("产物不存在不通过", verdicts["doc"].passed, False)

        # 7. 没有验收条但有产物与成功工具 → 有据通过
        task7 = make(brief, acceptance=[])
        verdicts = _fallback_verdicts([task7], {}, "AIError: 截断")
        check("无验收条但有产物", verdicts["doc"].passed, True)

        # 8. 工具提到但调用失败 → 不通过
        task8 = make(brief, acceptance=["用 write_file 写入"])
        task8.result.steps = [{"kind": "tool_end", "name": "write_file", "ok": False}]
        verdicts = _fallback_verdicts([task8], {}, "AIError: 截断")
        check("工具失败不通过", verdicts["doc"].passed, False)

    print(f"共 {CHECKS} 项检查，失败 {len(FAILS)} 项")
    for line in FAILS:
        print("× " + line)
    print("== 结论：" + ("通过" if not FAILS else "不通过") + " ==")
    return 0 if not FAILS else 1


def _blob(task: SubTask) -> str:
    from wda.plugins.subagent import _artifact_blob

    return _artifact_blob(task)


if __name__ == "__main__":
    raise SystemExit(main())
