"""工作流提炼与复用的确定性自测（不调模型、不联网、不碰真实数据目录）。

覆盖用户要的「三个化」里的可复用与自动识别：
- 一句「帮我把这个整理成一套完整可复现的工作流」要能识别
- 提炼出来的步骤必须来自真实派单（岗位、工具、依赖、验收、产物）
- 重跑指令要明确「重新执行、重新审阅、不沿用旧授权」
- 存、列、删三条路径都要真的落到隔离目录

跑法：.venv/Scripts/python.exe 脚本/工作流自测.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import wda.workflows as wf  # noqa: E402
from wda.plugins.subagent import BoardVerdict, SubagentPlugin, SubTask, SubTaskResult  # noqa: E402

FAILS: list[str] = []
CHECKS = 0


def check(name: str, got, want) -> None:
    global CHECKS
    CHECKS += 1
    if got != want:
        FAILS.append(f"{name}：期望 {want!r}，实际 {got!r}")


def task(board: str, *, started: float, deps=None, acceptance=None,
         tools=None, artifacts=None, employee: str = "x") -> SubTask:
    steps = [{"kind": "tool_end", "name": n, "ok": True} for n in (tools or [])]
    return SubTask(
        goal=f"{board} 板块的目标：读文件并回传要点", cwd="C:/tmp",
        board=board, batch="b1", employee_id=employee, started=started,
        acceptance=list(acceptance or []), depends_on=list(deps or []),
        tools=list(tools or []), artifacts=list(artifacts or []),
        report="已完成。", ok=True,
        result=SubTaskResult(ok=True, status="done", steps=steps, text="已完成。"),
        parent_session_key="local:me", parent_task_id="t1",
    )


class FakeKernel:
    def __init__(self) -> None:
        self.plugin = SubagentPlugin()
        info = task("info", started=1.0, tools=["read_text_file"],
                    acceptance=["回传资料编号 SZ-QA-17"])
        data = task("data", started=1.1, tools=["data.csv_summary"],
                    acceptance=["总缺口 75"])
        doc = task("doc", started=9.0, deps=["info", "data"], employee="doc_writer",
                   tools=["write_file"], acceptance=["只新建 brief.json 一份", "纯 JSON 无围栏"],
                   artifacts=[{"path": "C:/tmp/brief.json", "operation": "write",
                               "verified": True, "json_valid": True, "bytes": 10}])
        doc.plan_goal = doc.goal
        doc.goal += "\n\n已审阅依赖结果（data，直接作为事实使用，不要重新猜）：\n旧数据 999777"
        record = self.plugin._remember_audit
        record(batch="job1", brief="上一次任务，不应被提炼", tasks=[task("code", started=0.5)],
               verdicts={}, parent_session_key="local:me", parent_operation_id="older-turn")
        other = task("dispatch", started=15)
        other.parent_session_key = "local:other"
        record(batch="job1", brief="另一个会话，不应被提炼", tasks=[other], verdicts={},
               parent_session_key="local:other", parent_operation_id="newer-turn")
        record(batch="job1", brief="核对订单缺口并出简报", tasks=[info, data],
               verdicts={"info": BoardVerdict("info", True), "data": BoardVerdict("data", True)},
               parent_session_key="local:me", parent_operation_id="current-turn")
        record(batch="job2", brief="输出简报", tasks=[doc],
               verdicts={"doc": BoardVerdict("doc", False)}, parent_session_key="local:me",
               parent_operation_id="current-turn")
        data_retry = task("data", started=12.0, tools=data.tools, acceptance=data.acceptance)
        record(batch="job1", brief="不要用返工目标替换原目标", tasks=[data_retry],
               verdicts={"data": BoardVerdict("data", True)}, parent_session_key="local:me",
               parent_operation_id="current-turn")

    def get(self, name: str):
        return self.plugin if name == "subagent" else None


def main() -> int:
    # ---- 自动识别
    check("原句识别", wf.wants_save("朋友，帮我把这个整理成一套完整可复现的工作流。"), True)
    check("短句识别", wf.wants_save("把这套存成工作流"), True)
    check("命名那句也认", wf.wants_save("整理成工作流，叫 订单缺口排查"), True)
    check("提问不认", wf.wants_save("什么是工作流？"), False)
    check("拒绝不认", wf.wants_save("别保存，只说说工作流怎么做"), False)
    check("闲聊不认", wf.wants_save("今天天气不错"), False)

    with tempfile.TemporaryDirectory() as tmp:
        wf.DIR = Path(tmp) / "工作流"
        import wda.kernel as kernel_mod

        original = kernel_mod.get_kernel
        kernel_mod.get_kernel = lambda: FakeKernel()
        try:
            ok, saved = wf.build_from_session("local:me", name="")
            check("能提炼", ok, True)
            if ok:
                steps = saved["steps"]
                check("步骤数", len(steps), 3)
                check("步骤顺序按先决依赖排列，不受返工时间影响", [s["board"] for s in steps], ["info", "data", "doc"])
                check("同会话只使用最近一轮", saved["source_turn"], "current-turn")
                check("总目标属于所选轮次，不串会话或被返工覆盖", saved["goal"], "核对订单缺口并出简报")
                check("完成不等于审阅通过", [s["verified"] for s in steps], [True, True, False])
                check("历史依赖结论不进入模板", "999777" in str(saved), False)
                check("依赖保留", steps[2]["depends_on"], ["info", "data"])
                check("岗位保留", steps[2]["employee"], "doc_writer")
                check("工具保留", steps[1]["tools"], ["data.csv_summary"])
                check("验收保留", steps[2]["acceptance"],
                      ["只新建 brief.json 一份", "纯 JSON 无围栏"])
                check("产物保留", steps[2]["outputs"], ["C:/tmp/brief.json"])
                check("验收汇总", len(saved["verify"]), 4)

                text = wf.run_prompt(saved, {"dir": "D:/case"})
                check("指令含步骤", "1. " in text and "3. " in text, True)
                check("指令含本轮总目标", "本轮总目标：核对订单缺口并出简报" in text, True)
                check("指令不带历史依赖结论", "999777" in text, False)
                legacy = {**saved, "steps": [dict(steps[2], goal=steps[2]["goal"] +
                    "\n\n已审阅依赖结果（data，直接作为事实使用，不要重新猜）：\n旧数据 999777")]}
                check("旧模板重跑也不带历史依赖结论", "999777" in wf.run_prompt(legacy), False)
                check("指令含依赖", "依赖 info、data 先通过" in text, True)
                check("指令声明不重放", "不是重放历史工具调用" in text, True)
                check("指令含验收", "只新建 brief.json 一份" in text, True)
                check("占位替换可用", wf.run_prompt(saved, {"x": "y"}).count("{{") == 0, True)

            ok2, msg2 = wf.build_from_session("local:nobody")
            check("没有派单就明确说", ok2, False)
            check("说明里有下一步", "先让我" in str(msg2), True)

            items = wf.list_workflows()
            check("列表能读到", len(items), 1)
            wf.touch(saved["id"], passed=True, session="local:me", seconds=12.5)
            again = wf.get_workflow(saved["id"])
            check("重跑记录", bool(again.get("runs")), True)
            check("删除", wf.delete_workflow(saved["id"]), True)
            check("删完列表为空", len(wf.list_workflows()), 0)
        finally:
            kernel_mod.get_kernel = original

    print(f"共 {CHECKS} 项检查，失败 {len(FAILS)} 项")
    for line in FAILS:
        print("× " + line)
    print("== 结论：" + ("通过" if not FAILS else "不通过") + " ==")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
