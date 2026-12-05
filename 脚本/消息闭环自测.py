"""真实 app._handle 消息闭环自测。

只新增本文件；所有待测状态都在临时项目、临时会话和真实 SecurityGate 内完成。
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wda.app import Agent
from wda.coding.history import VersionHistory
from wda.coding.tools import ToolBox, ToolCall
from wda.coding.workspace import Workspace
from wda.config import AppConfig
from wda.modes.base import ModeContext
from wda.modes.coding.handler import CodingMode
from wda.modes.system import desktop_ops
from wda.schemas import InboundMessage, Mode
from wda.security import SecurityGate
import os

os.environ.setdefault("WDA_SELFTEST", "1")  # 自测不拉 MCP 子进程
from wda.session import SessionManager


class FakeBus:
    """只收集 Agent.bus 发出的消息，不启动任何适配器。"""

    def __init__(self) -> None:
        self.messages = []

    async def send(self, message) -> None:
        self.messages.append(message)


class TestAbort(RuntimeError):
    pass


async def main() -> int:
    defects: list[dict[str, str]] = []
    reports: list[str] = []

    def check(condition: bool, description: str) -> bool:
        if condition:
            return True
        defects.append({"file": "消息闭环自测.py", "line": "断言", "description": description})
        return False

    def need(condition: bool, description: str) -> None:
        if not check(condition, description):
            raise TestAbort(description)

    with tempfile.TemporaryDirectory(prefix="消息闭环-") as temp_dir:
        project = Path(temp_dir) / "临时项目 中文"
        project.mkdir()
        target = project / "示例 文件.py"
        target.write_text("value = 0\n", encoding="utf-8")

        # 版本记录必须由真实 ToolBox 初始化，不能直接伪造索引。
        ws = Workspace(project)
        bootstrap = ToolBox(ws, authorize=lambda _action, _params: None)
        need(
            bootstrap._t_edit_file(
                ToolCall("edit_file", {"path": target.name, "find": "value = 0", "replace": "value = 1"})
            ).ok,
            "ToolBox 初始化第一个版本失败",
        )
        need(
            bootstrap._t_edit_file(
                ToolCall("edit_file", {"path": target.name, "find": "value = 1", "replace": "value = 2"})
            ).ok,
            "ToolBox 初始化第二个版本失败",
        )
        history = VersionHistory(Workspace(project))
        need([r["version"] for r in history.records()] == ["v000001", "v000002"], "ToolBox 未初始化两个版本")
        reports.append("ToolBox 真实初始化 v000001/v000002")

        cfg = AppConfig()
        cfg.ai.api_key = ""
        cfg.ai.first_reply_budget = 60.0
        cfg.coding.effort = "fast"
        sessions = SessionManager()
        fakebus = FakeBus()
        executions: list[tuple[str, str, int]] = []

        def fail_get_ai(*_args, **_kwargs):
            raise AssertionError("消息闭环自测禁止 AI 调用")

        def real_run_command(command: str, *, timeout: int = 60, cwd: str = ""):
            """真实 subprocess，仅允许本测试的 Python 语法验证命令。"""
            if "compileall" not in command:
                raise AssertionError(f"自测执行了非预期命令：{command}")
            proc = subprocess.run(
                command,
                shell=True,
                cwd=cwd,
                capture_output=True,
                timeout=timeout,
            )
            output = (proc.stdout + proc.stderr).decode("utf-8", "replace")
            executions.append((command, cwd, proc.returncode))
            return desktop_ops.OpResult(
                proc.returncode == 0,
                output,
                data={"returncode": proc.returncode, "cwd": cwd},
            )

        with (
            patch("wda.app.get_config", return_value=cfg),
            patch("wda.security.get_config", return_value=cfg),
            patch("wda.config.get_config", return_value=cfg),
            patch("wda.app.get_sessions", return_value=sessions),
            patch("wda.app.get_ai", side_effect=fail_get_ai),
            patch("wda.router.get_ai", side_effect=fail_get_ai),
            patch("wda.modes.coding.handler.get_ai", side_effect=fail_get_ai),
            patch("wda.modes.coding.handler.profile_block", return_value=""),
            patch("wda.preamble.denied_keywords", return_value=None),
            patch.object(desktop_ops, "run_command", side_effect=real_run_command),
        ):
            # 真实 SecurityGate，且只把它注入本 Agent，不污染全局配置。
            from wda import security

            gate = SecurityGate()
            with patch("wda.app.get_gate", return_value=gate), patch("wda.security.get_gate", return_value=gate):
                agent = Agent()
                agent.modes[Mode.CODING] = CodingMode()
                agent.bus.register_outbound("local", fakebus.send)
                original_handle = agent.modes[Mode.CODING].handle

                async def handle_with_cfg(ctx):
                    # 生产 ctx 当前无 cfg；自测显式确认 handler 会按约定回退 get_config。
                    need(not hasattr(ctx, "cfg"), "生产 ModeContext 意外携带 cfg")
                    return await original_handle(ctx)

                agent.modes[Mode.CODING].handle = handle_with_cfg
                sender = "闭环自测用户"
                sent = 0

                async def handle(text: str):
                    nonlocal sent
                    before = len(fakebus.messages)
                    msg = InboundMessage(channel="local", sender=sender, text=text)
                    await agent._handle(msg)
                    await asyncio.sleep(0)
                    sent += 1
                    return msg, fakebus.messages[before:]

                def latest(outputs):
                    need(bool(outputs), "app._handle 没有产生 Outbound")
                    return outputs[-1]

                def operation_events(outputs):
                    return [
                        message
                        for message in outputs
                        if isinstance(getattr(message, "meta", None), dict)
                        and isinstance(message.meta.get("operation"), dict)
                    ]

                # 真实 app -> router -> CodingMode -> ToolBox：历史与 diff 不调用 AI。
                _, outputs = await handle(f'"{project}" 代码历史')
                need("v000001" in latest(outputs).text and "v000002" in latest(outputs).text,
                     "代码历史未从 app 路由到真实 handler")
                _, outputs = await handle(f'"{project}" 代码 diff')
                need("-value = 1" in latest(outputs).text and "+value = 2" in latest(outputs).text,
                     "代码 diff 未从 app 路由到真实 handler")
                need(not executions, "历史/diff 查询不应执行 subprocess")
                reports.append("app._handle 真实路由历史/diff，零 AI、零 subprocess")

                # 恢复：裸确认、错误编号均拒绝；正确编号执行写入，然后再次为真实验证命令确认。
                _, outputs = await handle(f'"{project}" 代码恢复 v000001')
                first = gate.peek_pending(f"local:{sender}")
                need(first is not None and first.action == "fs.overwrite", "代码恢复未进入真实 SecurityGate 挂起")
                first_meta = latest(outputs).meta.get("coding_confirmation", {})
                first_id = first.confirmation_id
                need(first_meta.get("confirmation_id") == first_id, "恢复结果缺少 coding_confirmation 编号")
                history_before_confirm = len(history.records())
                exec_before_confirm = len(executions)
                _, outputs = await handle("确认")
                need("确认无效" in latest(outputs).text, "裸确认未拒绝")
                need(gate.peek_pending(f"local:{sender}") is first, "裸确认错误地消费了待确认动作")
                need(target.read_text(encoding="utf-8") == "value = 2\n", "裸确认发生了文件执行")
                _, outputs = await handle("确认执行 wrongid")
                need("确认无效" in latest(outputs).text, "wrongid 未拒绝")
                need(gate.peek_pending(f"local:{sender}") is first, "wrongid 错误地消费了待确认动作")
                need(len(executions) == exec_before_confirm, "裸确认/wrongid 执行了 subprocess")
                need(len(history.records()) == history_before_confirm, "裸确认/wrongid 写入了版本历史")

                _, outputs = await handle(f"确认执行 {first_id}")
                verify = gate.peek_pending(f"local:{sender}")
                need(verify is not None and verify.action == "cmd.run", "正确编号未恢复并挂起第二次真实验证确认")
                need(target.read_text(encoding="utf-8") == "value = 1\n", "正确编号未执行恢复写入")
                need(len(history.records()) == history_before_confirm + 1, "恢复写入未新增版本历史")
                verify_id = verify.confirmation_id
                _, outputs = await handle(f"确认执行 {verify_id}")
                final = latest(outputs)
                need(final.meta.get("coding_confirmation") is None, "验证完成后仍残留 coding_confirmation")
                need("已完成" in final.text and "验证" in final.text, "最终结果不是 done/验证完成状态")
                need(gate.peek_pending(f"local:{sender}") is None, "最终结果后仍有待确认动作")
                need(len(executions) == exec_before_confirm + 1, "第二次确认未执行真实 subprocess")
                need(executions[-1][2] == 0, "真实 Python subprocess 退出码不是 0")

                # 结果完成后的确认重放不能再次执行，也不能新增历史。
                history_after_done = len(history.records())
                exec_after_done = len(executions)
                _, outputs = await handle(f"确认执行 {verify_id}")
                need("没有有效的待确认操作" in latest(outputs).text, "完成后重放确认未拒绝")
                need(len(executions) == exec_after_done, "完成后重放确认再次执行 subprocess")
                need(len(history.records()) == history_after_done, "完成后重放确认新增了版本历史")
                reports.append("裸确认/wrongid/正确编号/二次验证确认/done/重放全部闭环")

                # 代码撤销走同一条真实链路，验证也必须再次确认。
                _, outputs = await handle(f'"{project}" 代码撤销 v000001')
                undo = gate.peek_pending(f"local:{sender}")
                need(undo is not None and undo.action == "fs.overwrite", "代码撤销未挂起")
                _, outputs = await handle(f"确认执行 {undo.confirmation_id}")
                undo_verify = gate.peek_pending(f"local:{sender}")
                need(undo_verify is not None and undo_verify.action == "cmd.run", "代码撤销未挂起第二次验证确认")
                _, outputs = await handle(f"确认执行 {undo_verify.confirmation_id}")
                need(target.read_text(encoding="utf-8") == "value = 0\n", "代码撤销未恢复 before 内容")
                need(len(history.records()) == history_after_done + 1, "代码撤销未新增版本历史")
                reports.append("代码撤销 before 真实落盘并新增历史")

                # 取消：不落盘、不验证、不发送 subprocess。
                exec_before_cancel = len(executions)
                history_before_cancel = len(history.records())
                _, outputs = await handle(f'"{project}" 代码恢复 v000002')
                cancel_pending = gate.peek_pending(f"local:{sender}")
                need(cancel_pending is not None, "取消场景未产生待确认动作")
                _, outputs = await handle("取消")
                need("已取消待执行操作" in latest(outputs).text, "取消没有返回取消结果")
                need(target.read_text(encoding="utf-8") == "value = 0\n", "取消场景发生文件修改")
                need(len(executions) == exec_before_cancel and len(history.records()) == history_before_cancel,
                     "取消场景执行了验证或写入版本历史")

                # 过期：真实 PendingAction 过期后，正确编号也不能执行。
                exec_before_expire = len(executions)
                history_before_expire = len(history.records())
                _, outputs = await handle(f'"{project}" 代码恢复 v000002')
                expired = gate.peek_pending(f"local:{sender}")
                need(expired is not None, "过期场景未产生待确认动作")
                expired.created_at -= expired.ttl + 1
                _, outputs = await handle(f"确认执行 {expired.confirmation_id}")
                need("没有有效的待确认操作" in latest(outputs).text, "过期确认没有拒绝")
                need(target.read_text(encoding="utf-8") == "value = 0\n", "过期确认发生文件修改")
                need(len(executions) == exec_before_expire and len(history.records()) == history_before_expire,
                     "过期确认执行了验证或写入版本历史")
                reports.append("取消/过期均不执行、不验证、不新增历史")

                # 过程事件要求：事件必须经 app._step_stream 进入 fakebus，且最后事件先于结果。
                all_ops = operation_events(fakebus.messages)
                if not all_ops:
                    defects.append({
                        "file": "wda/coding/engine.py",
                        "line": "239",
                        "description": "真实 app._handle 的 direct ToolBox 恢复/验证流程没有向 _step_stream 发出 operation 事件。",
                        "patch": "在 _tool_flow 的 steps.append(...) 后调用 self.on_step(steps[-1])；保持该调用在 yield CodingResult 之前。",
                    })
                else:
                    grouped = {}
                    for i, message in enumerate(fakebus.messages):
                        grouped.setdefault(message.reply_to, []).append((i, message))
                    for reply_to, entries in grouped.items():
                        ops = [(i, m) for i, m in entries if m in all_ops]
                        if not ops:
                            continue
                        finals = [(i, m) for i, m in entries if m not in all_ops and m.kind != "ack"]
                        check(bool(finals) and max(i for i, _ in ops) < min(i for i, _ in finals),
                              f"operation 事件未先于同请求 {reply_to} 的结果")
                        seqs = [m.meta["operation"]["seq"] for _, m in ops]
                        check(seqs == list(range(1, len(seqs) + 1)), "过程事件顺序号不连续")
                reports.append("_step_stream 顺序检查已执行")

        print("消息闭环真实自测报告")
        for item in reports:
            print(f"  PASS {item}")
        if defects:
            print("发现程序缺陷（未修改公共文件）")
            for defect in defects:
                print(f"  BUG {defect['file']}:{defect['line']} {defect['description']}")
                if defect.get("patch"):
                    print(f"      最小补丁建议：{defect['patch']}")
            return 1
        print("全部要求通过")
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except TestAbort as exc:
        print(f"消息闭环自测中止：{exc}")
        raise SystemExit(1)
    except Exception:
        traceback.print_exc()
        raise SystemExit(1)
