"""代码能力主循环 —— 探索 → 计划 → 改 → **验证** → 评审。

设计的核心是「验证不许跳过」
--------------------------
绝大多数代码 Agent 的失败模式是同一个：它改完了，说「已完成」，
然后用户拿去跑，报错。它没验证，或者验证了但把失败悄悄咽了。

所以这里做了三道卡：

  1. **提示词里写死**：验证没过不许调 done
  2. **引擎里兜底**：只要动过文件，收尾前引擎自己再跑一次验证命令，
     把真实输出贴给模型看 —— 它说通过了不算，命令说通过才算
  3. **独立评审**：换个角色审 diff，专找「说了没做」

算力怎么堆（用户明确说不在乎 token）
----------------------------------
    effort="fast"    单次计划，8 轮上限，不评审
    effort="normal"  单次计划，16 轮，强制验证
    effort="max"     3 候选计划选优 + 16 轮 + 强制验证 + 独立评审 + 修复轮

规划错了后面全错，所以 max 在规划阶段花 3 倍是最划算的。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .workspace import MAX_FILE_BYTES, SKIP_DIRS

from ..logging_setup import get_logger
from . import prompts
from .checkpoint import CheckpointStore
from .tools import TOOL_SPEC, ToolBox, ToolCall, parse_tool_call
from .workspace import Workspace
from . import verify

log = get_logger("coding.engine")


class _CodingPause(BaseException):
    """验证命中确认时，把控制权交回会话层而不是吞成执行失败。"""


#: 各档位的轮数上限。轮数不是浪费 —— 卡在 8 轮的任务，给到 24 轮常常就做完了。
EFFORT = {
    "fast":   {"plan": 1, "turns": 8,  "review": False},
    "normal": {"plan": 1, "turns": 16, "review": False},
    "max":    {"plan": 3, "turns": 24, "review": True},
}

@dataclass
class CodingResult:
    ok: bool
    summary: str
    steps: list[str] = field(default_factory=list)
    touched: list[str] = field(default_factory=list)
    turns: int = 0
    verified: bool = False
    verify_output: str = ""
    effort: str = "normal"
    verify_status: str = "not_run"
    pending: object | None = None
    checkpoint_error: str = ""
    resume_hint: str = ""
    #: MCP 工具写到工作区之外的文件（绝对路径）。
    #: >> 必须放在所有位置参数之后 <<：全项目大量用位置参数构造
    #: CodingResult(ok, summary, steps, touched, turns, ...)，
    #: 插在中间会把 turns 静默吞进这个字段 —— 报告里「耗时 0 轮」。
    #: 和 touched 分开也是因为：touched 是工作区内的相对路径，
    #: 能被 diff/验证/评审消费；外部绝对路径不能，混进去会让
    #: 验证器去解析一个它不认识的路径。
    external: list[str] = field(default_factory=list)

    def render(self) -> str:
        from ..textfmt import kv_block

        head = "已完成" if self.ok else "没做完"
        pairs = [
            ("耗时", f"{self.turns} 轮"),
            ("强度", self.effort),
            ("验证", "未完成" if self.verify_status == "incomplete" else
             ("通过" if self.verified else ("未通过" if self.verify_output else "未执行"))),
        ]
        if self.touched:
            pairs.append(("改动", "、".join(self.touched[:6])))
        if self.external:
            # >> 别把它混进「改动」<<：那些文件不在工作区里，
            # 验证器和评审都没见过它们，混报会让「验证通过」变得没有意义。
            pairs.append(("MCP 写出", f"{len(self.external)} 个文件（工作区之外，未验证）"))

        lines = [f"{head}    {self.summary}", "", kv_block(pairs)]

        if self.external:
            lines.append("")
            lines.append("MCP 写出的文件（工作区之外，引擎未做验证）")
            for f in self.external[:10]:
                lines.append(f"  {f}")
            if len(self.external) > 10:
                lines.append(f"  …（另有 {len(self.external) - 10} 个）")

        if self.steps:
            lines.append("")
            lines.append("过程")
            for s in self.steps[-10:]:
                lines.append(f"  ▸ {s}")

        if self.pending is not None:
            lines.append("")
            lines.append("当前状态")
            lines.append("  等待确认后继续，不会执行未确认的高危操作。")
        if self.resume_hint:
            lines.append("")
            lines.append("恢复提示")
            lines.append(f"  {self.resume_hint}")
        if self.checkpoint_error:
            lines.append("")
            lines.append("检查点")
            lines.append(f"  保存失败：{self.checkpoint_error}")

        if self.verify_output:
            lines.append("")
            lines.append("验证输出")
            body = self.verify_output.strip()
            if len(body) > 1200:
                body = body[:1200] + "\n…（已截断）"
            lines.append("```")
            lines.append(body)
            lines.append("```")
        return "\n".join(lines)


class CodingEngine:
    """一次代码任务的执行者。

    依赖注入的三样东西（都不在这里实现）：
        ai        模型客户端       —— 这样引擎不绑死在某个供应商上
        executor  跑命令            —— 走安全闸门，高危命令要确认
        profile   用户档案文本      —— 「启动方式别用 .bat」对写代码同样算数
    """

    def __init__(
        self,
        root: Path,
        *,
        ai,
        executor: Callable[[str, str], Awaitable[tuple[int, str]]] | None = None,
        profile: str = "",
        effort: str = "max",
        on_step: Callable[[str], None] | None = None,
        on_progress: Callable[[dict], Awaitable[None]] | None = None,
        max_file_reads: int = 60,
        verify_timeout: float = 300,
        authorize: Callable | None = None,
        owner: str = "",
        employee_id: str = "",
        task_id: str = "",
        operation_id: str = "",
        confine_root: str = "",
    ) -> None:
        # root 由调用方明确选择，不向上扩大到 Agent 或其他项目。
        self.ws = Workspace(root)
        self.ai = ai
        self.executor = executor
        self.profile = profile
        self.employee_id = str(employee_id or "").strip()
        #: 子任务追踪字段。子任务必须在 ``cwd`` 之内工作 ——
        #: 否则「给这一块派了个目录」只是提示词里的一句话，不是边界。
        self.task_id = str(task_id or "").strip()
        self.operation_id = str(operation_id or "").strip()
        #: 子任务的目录边界；空值 = 不额外限制（主任务）。
        self.confine_root = str(confine_root or "").strip()
        self.effort = effort if effort in EFFORT else "normal"
        self.cfg = dict(EFFORT[self.effort])   # 复制一份，别污染模块级常量
        # 用户手动指定每轮工具调用上限（0 = 用档位默认）。
        # 用户明说「10 次 / 20 次 / 500 次我都要能调」——
        # 上限算错的代价是对称的：太小做不完，太大只是慢一点。
        override = 0
        try:
            from ..config import get_config

            override = int(get_config().coding.max_tool_calls_per_turn or 0)
        except Exception as exc:  # noqa: BLE001
            log.debug("读工具调用上限失败：%s", exc)
        if override > 0:
            self.cfg["turns"] = override
        self.on_step = on_step or (lambda _s: None)
        #: 实时过程上报（thinking / tool_start / tool_end）。
        #: 和普通对话走**同一条** progress 通道，前端那套`.steps` 栏直接复用。
        #: 以前 coding 通道只有 operation 记录（"看清项目：xxx"），
        #: 用户看不到模型自己想什么、正在调哪个工具 —— 那正是他不敢放手的原因。
        self.on_progress = on_progress
        self._tool_seq = 0
        self.box = ToolBox(self.ws, authorize=authorize)
        self.verify_timeout = verify_timeout
        self.verify_status = "not_run"
        #: 已连接的 MCP 工具（任务开始时快照一次）。为空就是没接 MCP，
        #: 模型看不见这些工具 —— 这是有意的：报了不存在的工具比不报更糟。
        self._mcp_tools: list = []
        #: MCP 工具写到工作区之外的路径（绝对路径）。
        #: 和 box.touched 分开记：沙箱账本不能塞外部路径
        #: （验证器/评审会去 ws.resolve 它，解析不了就是硬报错）。
        self._mcp_written: list[str] = []
        #: 实时思考已推送到的位置（累计全文长度）。
        #: on_reasoning 推的是**全文**，而前端是追加渲染 —— 不记着就会
        #: 把同一句话显示 N 遍（实测一句 reasoning 刷了 24 次）。
        #: 存在引擎上而不是闭包里：收尾补推也要用它，两处得是同一个值。
        self._think_prefix: str = ""
        self.box._t_run = self._run_command       # 注入真实执行器
        self._file_reads = 0
        self._segment_file_reads = 0
        self._segment_file_read_base = 0
        self.run_turns = 0
        self.max_file_reads = max_file_reads
        self._workflow = None
        self._pending = None
        self._pending_call = None
        self._driving = False
        self._verify_state = None
        self._verify_uncovered: list[str] = []
        self.checkpoints = CheckpointStore(self.ws, owner) if owner else None
        self.task = ""
        self.history = []
        self.repo = ""
        self.plan = ""
        self.msgs = []
        self.phase = "scan"
        self.turns = 0
        self.repair_rounds = 0
        self.done_summary = ""
        self.last_err = ""
        self.completed_by_model = False
        self.budget_exhausted = False
        self.uncertain_execution = False
        self.verify_output = ""
        self._checkpoint_status = "active"
        self._checkpoint_error = ""
        self._steps: list[str] = []
        self._resume_hint = ""
        self._workspace_fingerprint = None
        self._verify_fingerprint = None
        self._review_must_fix = ""
        self._pending_metadata = None
        # on_progress 必须在 __init__ 里就位后才能包 —— 套一层是唯一口径。
        self.ai = self._wrap_ai(self.ai)

    @property
    def pending(self):
        return self._pending

    async def _report(self, event: dict) -> None:
        """把一条过程事件推给上层。

        **绝不能让上报失败影响任务** —— 进度是给人看的，
        挂了只该少显示几行字，不该把代码任务带崩。所以这里吞异常，
        但留debug 日志（别学之前那个 `except: pass` 的反面教材：
        完全不留痕就会变成「静默失效」，最难查）。
        """
        cb = self.on_progress
        if cb is None:
            return
        try:
            await cb(event)
        except Exception as exc:  # noqa: BLE001
            log.debug("coding 进度上报失败（忽略）：%s", exc, exc_info=True)

    async def _flush_thinking(self, text: str) -> None:
        """把这一轮**还没推出去**的思考尾巴补上，然后清空基准。

        为什么单独一个方法（而不是复用实时通道）：
          · 实时通道是 fire-and-forget 的（热路径，每几百毫秒一次）；
            这里要 await ——「模型调用返回时思考已完整上屏」是契约，
            fire-and-forget 的话调用方紧接着读事件就可能读不到。
          · 非推理模型返回空串是正常的，直接跳过，不占位。
        """
        s = str(text or "")
        prev = self._think_prefix
        delta = s[len(prev):] if s.startswith(prev) else s
        self._think_prefix = ""
        if delta.strip():
            await self._report({"kind": "thinking", "text": delta})

    def _wrap_ai(self, ai):
        """给模型客户端套一层，把思考内容自动转发出去。

        **为什么不逐个调用点加**：这个文件里有 6 处 `self.ai.chat(...)`，
        逐个改有两重坏处 ——
          · 一定会漏一处，漏了就是「有时候有有时候没有」；
          · 以后新加调用点又忘了加，进度就悄悄缺一段。
        套一层就只有一个口子，新增调用点自动继承。

        >> 2026-10-16 加了实时推送<<
        原来只在 ``chat`` **返回之后**报一次思考内容 ——
        而推理模型思考几十秒，那段时间界面上什么都没有。
        用户原话「看不到执行过程就不敢让它跑」，
        而「等它想」恰恰是最需要看见的一段。
        现在用 ``ai.chat(on_reasoning=...)`` 把增量实时转出去。
        """
        if ai is None or self.on_progress is None:
            return ai
        engine = self

        class _ProgressAI:
            """只做转发，不碰参数也不碰返回值 —— 行为必须与原客户端一致。"""

            def __getattr__(self, name):
                return getattr(ai, name)

            #: 已推送的累计全文。on_reasoning 每次推的是**全文**（不是增量），
            #: 而前端把收到的文本**追加**渲染。不去重 = 同一句被拼 20 遍
            #: （实测踩过：一句 reasoning 重复 24 次，进度栏全是废话）。
            #: 累计全文单调增长，所以记下已推前缀、本次只推新增部分；
            #: 若供应商中途改写了正文（前缀对不上），就整段重推——
            #: 宁可多一次也不能让思考内容缺段。
            def _live(self, text: str):
                """实时推一段思考。**这是同步热路径**，只能 fire-and-forget。"""
                s = str(text or "")
                if not s:
                    return
                try:
                    prev = engine._think_prefix
                    delta = s[len(prev):] if s.startswith(prev) else s
                    engine._think_prefix = s
                    if not delta:
                        return
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        # 供应商同步回调若发生在事件循环外，不能创建悬空协程；
                        # 本轮收尾仍会通过 _flush_thinking 补发完整内容。
                        log.debug("思考实时推送跳过：当前线程没有运行中的事件循环")
                        return
                    loop.create_task(
                        engine._report({"kind": "thinking", "text": delta, "live": True}))
                except Exception as exc:  # noqa: BLE001
                    # 推不出去不该让这次调用失败 —— 它只是个展示钩子
                    log.debug("思考实时推送失败（忽略）：%s", exc, exc_info=True)

            async def chat(self, messages, **kw):
                # >> 别覆盖调用方自己传的 on_reasoning<<
                # 万一有人已经传了，再传就把他的钩子顶掉了。
                kw.setdefault("on_reasoning", self._live)
                # 每轮从空前缀开始：上一轮的结尾留着，下一轮的头几帧会被
                # 误判成「已推过的内容」而整段丢掉 = 思考缺一段。
                engine._think_prefix = ""
                reply = await ai.chat(messages, **kw)
                # 收尾：把还没推过的尾巴补上。
                # >> 收尾要 await，不能走 _live 的 fire-and-forget <<
                # 实时段才是热路径（每几百毫秒一次，await 会拖慢流）；
                # 收尾只发生一次，await 才保证「调用返回时思考已完整上屏」。
                # 之前用 _live 顺手，测试立刻读事件列表就读不到——
                # 靠 await 才有的确定性，不能为了少写一行把它丢掉。
                await engine._flush_thinking(getattr(reply, "reasoning", ""))
                return reply

            async def chat_json(self, messages, **kw):
                # chat_json 内部调的是 ai.chat（不是 self.chat），
                # 所以拿不到 ChatResult —— 只能退回读实例上的 last_reasoning。
                kw.setdefault("on_reasoning", self._live)
                engine._think_prefix = ""
                out = await ai.chat_json(messages, **kw)
                # 同 chat：收尾只推未推过的尾巴，避免界面重复一段
                await engine._flush_thinking(getattr(ai, "last_reasoning", ""))
                return out

            async def chat_text(self, messages, **kw):
                engine._think_prefix = ""
                return await ai.chat_text(messages, **kw)

        return _ProgressAI()

    async def _tool_begin(self, call) -> str:
        """工具调用开始：先报一条 running 状态，让用户知道正在动手。"""
        self._tool_seq += 1
        tid = f"c{self._tool_seq}"
        await self._report({
            "kind": "tool_start",
            "id": tid,
            "name": getattr(call, "tool", "") or "",
            "label": _tool_label(getattr(call, "tool", "") or ""),
            "detail": _brief(getattr(call, "args", None) or {}),
        })
        return tid

    async def _tool_end(self, tid: str, call, result, ms: int) -> None:
        await self._report({
            "kind": "tool_end",
            "id": tid,
            "ok": bool(getattr(result, "ok", True)),
            "ms": ms,
            "summary": _describe_call(call, result, self.box),
        })

    def _safe_rel(self, rel: str) -> bool:
        try:
            raw = str(rel)
            if not raw or raw != raw.strip() or "\\" in raw:
                return False
            self.ws.resolve(raw)
            return raw not in {".", ""} and all(part not in {".", ".."} for part in raw.split("/"))
        except (ValueError, OSError):
            return False

    def _fingerprint_sync(self) -> dict:
        max_files = min(4000, max(1, int(self.ws.max_files)))
        max_bytes = 32 * 1024 * 1024
        entries: dict[str, str] = {}
        total = 0
        for directory, dirnames, names in __import__("os").walk(self.ws.root):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in SKIP_DIRS and not d.startswith(".")
                                 and not self.ws.is_reparse(Path(directory) / d))
            for name in sorted(names):
                if name.startswith(".") or name in {"Thumbs.db", "desktop.ini"}:
                    continue
                path = Path(directory) / name
                if self.ws.is_reparse(path) or not path.is_file():
                    continue
                rel = self.ws.rel_of(path)
                size = path.stat().st_size
                if len(entries) >= max_files or total + size > max_bytes:
                    raise ValueError("工作区依赖指纹超过文件数或 32MB 上限，拒绝复用验证游标")
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                entries[rel] = digest
                total += size
        encoded = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        return {"digest": hashlib.sha256(encoded).hexdigest(), "files": len(entries),
                "bytes": total, "entries": entries}

    async def _fingerprint(self) -> dict:
        return await asyncio.to_thread(self._fingerprint_sync)

    def validate_checkpoint_state(self, state: dict) -> dict:
        """在恢复或本地状态操作前，用当前员工身份校验检查点。"""
        return self._validate_checkpoint(state)

    def _validate_checkpoint(self, state: dict) -> dict:
        if type(state) is not dict:
            raise ValueError("checkpoint state 必须是 dict")
        required = {"schema", "status", "reason", "updated_at", "task", "history", "repo", "plan",
                    "msgs", "phase", "turns", "run_turns", "repair_rounds", "done_summary", "last_err",
                    "completed_by_model", "budget_exhausted", "verify_status", "verify_output", "verify_state",
                    "verify_uncovered", "file_reads", "touched", "mcp_written", "before", "pending_call",
                    "pending_metadata", "uncertain_execution", "steps", "resume_context", "review_must_fix",
                    "employee_id"}
        if type(state.get("schema")) is not int or state["schema"] != 3:
            raise ValueError("checkpoint state schema 错误")
        if "employee_id" not in state:
            raise ValueError("旧 schema3 检查点缺少 employee_id，无法验证身份，拒绝使用")
        if set(state) != required:
            raise ValueError("checkpoint state 字段错误")
        if type(state["employee_id"]) is not str or state["employee_id"] != state["employee_id"].strip():
            raise ValueError("checkpoint employee_id 格式错误")
        if state["employee_id"] != self.employee_id:
            raise ValueError("checkpoint employee_id 不匹配，拒绝恢复或覆盖")
        if state["status"] not in {"active", "paused", "interrupted", "failed", "cancelled", "completed", "abandoned"}:
            raise ValueError("checkpoint status 错误")
        if type(state["task"]) is not str or not state["task"].strip():
            raise ValueError("checkpoint task 必须是非空字符串")
        if type(state["history"]) is not list or type(state["repo"]) is not str or type(state["plan"]) is not str:
            raise ValueError("checkpoint history/repo/plan 类型错误")
        roles = {"system", "user", "assistant", "tool"}
        # 允许的工具协议附加字段（原生 function calling 的三件套）
        _msg_ok = {"role", "content", "tool_calls", "tool_call_id", "name"}
        if (type(state["msgs"]) is not list or any(type(m) is not dict or not set(m) <= _msg_ok
                or m["role"] not in roles or type(m.get("content", "")) is not str
                for m in state["msgs"])):
            raise ValueError("checkpoint msgs 格式错误")
        for key in ("turns", "run_turns", "repair_rounds", "file_reads"):
            if type(state[key]) is not int or state[key] < 0:
                raise ValueError(f"checkpoint {key} 必须是非负整数")
        for key in ("completed_by_model", "budget_exhausted", "uncertain_execution"):
            if type(state[key]) is not bool:
                raise ValueError(f"checkpoint {key} 必须是 bool")
        if state["verify_status"] not in {"not_run", "incomplete", "failed", "passed"}:
            raise ValueError("checkpoint verify_status 错误")
        if not all(type(x) is str for x in state["verify_uncovered"] + state["steps"]):
            raise ValueError("checkpoint steps/verify_uncovered 格式错误")
        touched = state["touched"]
        if type(touched) is not list or not all(type(x) is str and self._safe_rel(x) for x in touched):
            raise ValueError("checkpoint touched 路径错误")
        # mcp_written：MCP 写到工作区外的绝对路径，和 touched 分开校验。
        # touched 必须是工作区内相对路径（_safe_rel）；mcp_written 必须是
        # 工作区外绝对路径 —— 两套判据不能混用。
        mcp_written = state["mcp_written"]
        if type(mcp_written) is not list or not all(
                type(x) is str and _is_external_abs(x) for x in mcp_written):
            raise ValueError("checkpoint mcp_written 格式错误")
        before = state["before"]
        if type(before) is not dict or set(before) != set(touched):
            raise ValueError("checkpoint before 必须精确覆盖 touched")
        if any(not (v is None or type(v) is str) or (isinstance(v, str) and len(v.encode()) > MAX_FILE_BYTES)
               for v in before.values()):
            raise ValueError("checkpoint before 内容错误或被截断")
        pending = state["pending_call"]
        if pending is not None and (type(pending) is not dict or set(pending) != {"tool", "args"}
                                    or type(pending["tool"]) is not str or type(pending["args"]) is not dict):
            raise ValueError("checkpoint pending_call 错误")
        metadata = state["pending_metadata"]
        if metadata is not None and (type(metadata) is not dict or set(metadata) != {"current"}
                                     or type(metadata["current"]) is not dict
                                     or any(not self._safe_rel(k) or not (v is None or re.fullmatch(r"[0-9a-f]{64}", v or ""))
                                            for k, v in metadata["current"].items())):
            raise ValueError("checkpoint pending metadata 错误")
        verify = state["verify_state"]
        if verify is not None:
            if type(verify) is not dict or set(verify) != {"cmds", "index", "outputs", "environment_failed", "failed", "fingerprint"}:
                raise ValueError("checkpoint verify_state 字段错误")
            if (type(verify["cmds"]) is not list or not all(type(x) is str for x in verify["cmds"])
                    or type(verify["index"]) is not int or not 0 <= verify["index"] <= len(verify["cmds"])
                    or type(verify["outputs"]) is not list or not all(type(x) is str for x in verify["outputs"])
                    or type(verify["environment_failed"]) is not bool or type(verify["failed"]) is not bool):
                raise ValueError("checkpoint verify_state 值错误")
            fp = verify["fingerprint"]
            if type(fp) is not dict or set(fp) != {"digest", "files", "bytes", "entries"}:
                raise ValueError("checkpoint verify fingerprint 错误")
            if (type(fp["digest"]) is not str or type(fp["files"]) is not int or type(fp["bytes"]) is not int
                    or type(fp["entries"]) is not dict or len(fp["entries"]) != fp["files"]
                    or any(not self._safe_rel(k) or type(v) is not str or not re.fullmatch(r"[0-9a-f]{64}", v)
                           for k, v in fp["entries"].items())):
                raise ValueError("checkpoint verify fingerprint 值错误")
        if not (state["pending_metadata"] is None or state["pending_call"] is not None):
            raise ValueError("checkpoint pending metadata 无 pending_call")
        return state

    def _pending_paths(self, call) -> list[str]:
        paths = []
        for key in ("path",):
            value = call.get(key)
            if isinstance(value, str) and self._safe_rel(value):
                paths.append(value)
        patch = call.get("patch")
        if isinstance(patch, str):
            paths.extend(re.findall(r"\\*\\*\\* (?:Update|Add|Delete) File: ([^\\r\\n]+)", patch))
        return list(dict.fromkeys(p for p in paths if self._safe_rel(p)))

    def _pending_snapshot(self, call) -> dict:
        current = {}
        for rel in self._pending_paths(call):
            p = self.ws.resolve(rel)
            if not p.exists():
                current[rel] = None
            else:
                text, err = self.ws.read_raw(rel)
                if err:
                    raise ValueError(err)
                current[rel] = hashlib.sha256(text.encode()).hexdigest()
        return {"current": current}

    def _check_pending_snapshot(self, metadata: dict | None) -> str | None:
        if not metadata:
            return None
        for rel, expected in metadata["current"].items():
            p = self.ws.resolve(rel)
            actual = None
            if p.exists():
                text, err = self.ws.read_raw(rel)
                if err:
                    return f"无法核实待执行文件：{rel}"
                actual = hashlib.sha256(text.encode()).hexdigest()
            if actual != expected:
                return f"待执行操作前文件已变化，拒绝自动重放：{rel}"
        return None

    async def _save_checkpoint(self, status="active", reason="", pending_call=None):
        if self.checkpoints is None:
            return True
        if not (self.task or "").strip():
            # 没有任务目标（例如直接版本查询/恢复）不写快照，
            # 避免覆盖同会话里可恢复的长任务，或写入读不回来的空任务数据。
            return True
        try:
            call = pending_call if pending_call is not None else self._pending_call
            if call is None:
                self._pending_metadata = None
            if call is not None and not isinstance(call, dict):
                call = {"tool": call.tool, "args": call.args}
            verify_state = self._verify_state
            try:
                json.dumps(verify_state)
            except (TypeError, ValueError):
                verify_state = None
            if call is not None and self._pending_metadata is None:
                self._pending_metadata = self._pending_snapshot(call)
            payload = {
                # schema 2→3（2026-10-17）：新增 mcp_written 字段。
                # 不进去的话恢复段归零：MCP 写过三个文件的任务，
                # 恢复后一句「我做完了」直接空调 done，
                # did_work 三判据全空 —— 被当成「什么都没做」判失败。
                # 旧检查点（schema 2）按既有设计拒载，不静默兼容。
                "schema": 3, "employee_id": self.employee_id, "status": status, "reason": reason,
                "updated_at": time.time(), "task": self.task,
                "history": self.history[-6:], "repo": self.repo, "plan": self.plan,
                "msgs": [{k: v for k, v in (
                          ("role", m.get("role")),
                          ("content", str(m.get("content") or "")),
                          # 原生工具协议的三件套必须一起存，
                          # 否则续跑时只剩孤儿 tool 消息，模型会看不懂。
                          ("tool_calls", m.get("tool_calls")),
                          ("tool_call_id", m.get("tool_call_id")),
                          ("name", m.get("name")),
                      ) if v not in (None, "")}
                         for m in self.msgs],
                "phase": self.phase, "turns": self.turns, "run_turns": getattr(self, "run_turns", self.turns),
                "repair_rounds": self.repair_rounds, "done_summary": self.done_summary,
                "last_err": self.last_err, "completed_by_model": self.completed_by_model,
                "budget_exhausted": self.budget_exhausted,
                "verify_status": self.verify_status, "verify_output": self.verify_output[:12000],
                "verify_state": verify_state, "verify_uncovered": list(self._verify_uncovered),
                "file_reads": self._file_reads, "touched": list(self.box.touched),
                "mcp_written": list(self._mcp_written),
                "before": {p: text if isinstance(text, str) else None for p, text in self.box.before.items()},
                "pending_call": call, "pending_metadata": self._pending_metadata,
                "uncertain_execution": self.uncertain_execution,
                "steps": list(self._steps[-80:]), "resume_context": self._resume_context(),
                "review_must_fix": self._review_must_fix,
            }
            # 在线程启动前复制可变状态，避免验证游标在序列化期间变化。
            payload = json.loads(json.dumps(payload, ensure_ascii=False))
            await asyncio.to_thread(self.checkpoints.save, payload)
            self._checkpoint_status = status
            self._checkpoint_error = ""
            return True
        except Exception as exc:
            self._checkpoint_error = "检查点保存失败，请不要依赖自动恢复。"
            log.warning("保存代码任务检查点失败：%s", type(exc).__name__)
            return False

    def _resume_context(self) -> str:
        return (f"原始任务：{self.task}\n改动文件：{', '.join(self.box.touched) or '无'}\n"
                f"验证状态：{self.verify_status}\n验证失败证据：{self.verify_output[-4000:]}\n"
                f"评审必须修复：{self._review_must_fix}")

    async def load_checkpoint(self) -> dict | None:
        """读取当前工作区和用户的任务快照；读取异常记录后原样抛出。"""
        if self.checkpoints is None:
            return None
        try:
            state = await asyncio.to_thread(self.checkpoints.load)
            return None if state is None else self._validate_checkpoint(state)
        except Exception as exc:
            log.warning("读取代码任务检查点失败：%s", exc)
            raise

    async def has_resumable_checkpoint(self) -> bool:
        """检查是否存在状态可恢复且执行结果确定的任务快照。"""
        state = await self.load_checkpoint()
        return bool(state and state.get("status") in
                    {"active", "paused", "interrupted", "failed"}
                    and not state.get("uncertain_execution", False))

    async def resume_saved(self) -> CodingResult:
        """从快照重建任务；旧确认对象和旧授权均不会作为批准依据。"""
        if self._workflow is not None:
            return CodingResult(False, "当前代码任务尚未结束，不能重建续跑。", effort=self.effort)
        await self._load_mcp_tools()
        try:
            state = await self.load_checkpoint()
        except Exception as exc:  # noqa: BLE001
            return CodingResult(
                False,
                f"读取任务快照失败：{exc}；无法自动恢复，不会覆盖原快照。",
                effort=self.effort,
            )
        if not state:
            return CodingResult(False, "没有可恢复的代码任务。", effort=self.effort)
        if state.get("uncertain_execution"):
            return CodingResult(False, "上次操作的执行结果不确定，请人工核实；不会自动重放。", effort=self.effort)
        if state.get("status") not in {"active", "paused", "interrupted", "failed"}:
            return CodingResult(False, "代码任务已完成、取消或放弃，不能恢复。", effort=self.effort)
        if state.get("pending_call") is not None:
            mismatch = self._check_pending_snapshot(state.get("pending_metadata"))
            if mismatch:
                return CodingResult(False, mismatch, effort=self.effort,
                                    resume_hint="待确认操作的文件已变化，请重新发起操作。")
        self._restore_checkpoint_state(state)
        persisted_pending = state.get("pending_call")
        self._pending = None
        self._pending_call = None
        self._pending_metadata = None
        if persisted_pending:
            self._resume_hint = "上次待确认操作不会复用旧授权；请重新确认后再执行。"
        self._workflow = self._run_flow(self.task, self.history, resume_state=state)
        return await self._drive()

    def _restore_checkpoint_state(self, state):
        for name in ("task", "history", "repo", "plan", "msgs", "phase", "turns",
                     "repair_rounds", "done_summary", "last_err", "completed_by_model",
                     "budget_exhausted", "uncertain_execution", "verify_status", "verify_output",
                     "run_turns", "review_must_fix", "resume_context"):
            if name in state:
                setattr(self, name, state[name])
        self.box.touched = list(state.get("touched", []))
        self._mcp_written = list(state.get("mcp_written", []))
        self.box.before = dict(state.get("before", {}))
        self._verify_state = state.get("verify_state")
        self._verify_uncovered = list(state.get("verify_uncovered", []))
        self._file_reads = state.get("file_reads", 0)
        self._segment_file_reads = 0
        self._segment_file_read_base = self._file_reads
        self.run_turns = state.get("run_turns", self.turns)
        self._steps = list(state.get("steps", []))
        self._review_must_fix = state.get("review_must_fix", "")
        self._resume_hint = state.get("resume_context", "")
        # 上一段的失败原因归入历史证据：恢复本就是为了再试一次，
        # 它不应被当作本次运行的失败来阻塞完成判定；本次新产生的错误照常拦截。
        if self.last_err:
            self._resume_hint = (self._resume_hint + "\n上次错误：" + self.last_err).strip()
            self.last_err = ""
        self._pending_metadata = state.get("pending_metadata")

    def _sync_flow_state(self, state):
        for name in ("repo", "plan", "msgs", "turns", "repair_rounds", "done_summary",
                     "last_err", "completed_by_model", "budget_exhausted"):
            if name in state:
                setattr(self, name, state[name])
        if "vout" in state:
            self.verify_output = state["vout"]

    async def release(self) -> None:
        """仅释放当前 workflow，不改变失败/暂停快照状态。"""
        workflow, self._workflow = self._workflow, None
        self._pending = None
        self._pending_call = None
        if workflow is not None:
            await workflow.aclose()

    async def discard(self, preserve_checkpoint: bool = False, reason="") -> None:
        """释放 workflow；终态由调用方语义决定，绝不默认覆盖成完成。"""
        if preserve_checkpoint:
            if reason == "abandoned":
                status = "abandoned"
            else:
                status = self._checkpoint_status if self._checkpoint_status in {"failed", "interrupted", "paused", "active"} else "paused"
            await self._save_checkpoint(status, reason)
        else:
            status = ("completed" if reason == "completed" else
                      "abandoned" if reason == "abandoned" else "cancelled")
            if reason == "session_cleared":
                if self.checkpoints is not None:
                    await asyncio.to_thread(self.checkpoints.delete)
            else:
                await self._save_checkpoint(status, reason or status)
        await self.release()

    async def _drive(self) -> CodingResult:
        if self._driving:
            return CodingResult(False, "代码任务正在执行，不能重复续跑。", effort=self.effort)
        self._driving = True
        try:
            result = await anext(self._workflow)
            self._pending = getattr(result, "pending", None)
            if self._pending is None:
                self.verify_output = result.verify_output
                if result.ok:
                    await self.discard(reason="completed")
                else:
                    self._checkpoint_status = "failed"
                    await self._save_checkpoint("failed", result.summary)
                    await self.release()
                result.checkpoint_error = self._checkpoint_error
                result.resume_hint = ("可恢复失败任务；会保留原任务、改动和验证证据。"
                                      if not result.ok else "")
            return result
        except _CodingPause:
            raise
        except BaseException as exc:
            reason = f"{type(exc).__name__}: {exc}"
            self._checkpoint_status = "interrupted"
            await self._save_checkpoint("interrupted", reason)
            await self.discard(preserve_checkpoint=True, reason=reason)
            raise
        finally:
            self._driving = False

    async def resume_confirmed(self) -> CodingResult:
        """继续原生成器，批准的调用不重新交给模型生成。"""
        if self._workflow is None or self._pending is None:
            return CodingResult(False, "没有可恢复的代码操作。", effort=self.effort)
        if getattr(self._pending, "expired", False):
            await self.discard()
            return CodingResult(False, "代码确认已过期，请重新发起。", effort=self.effort)
        return await self._drive()

    async def _dispatch_confirmable(self, call):
        self._pending_call = call
        self._pending_metadata = self._pending_snapshot(call)
        self.uncertain_execution = call.tool in {
            "edit_file", "apply_patch", "write_file", "delete_file", "restore"}
        await self._save_checkpoint()
        # 进度上报挂在**这一层**而不是各个调用点：这里是所有工具调用的
        # 唯一必经之路（实现循环、修复、评审、续跑都走它），
        # 挂多处就一定会漏一处，然后变成「有时候有有时候没有」。
        tid = await self._tool_begin(call)
        t0 = time.perf_counter()
        try:
            result = await self._dispatch(call)
        except _CodingPause:
            await self._report({"kind": "tool_end", "id": tid,
                                "ok": False, "ms": int((time.perf_counter() - t0) * 1000),
                                "summary": "已挂起，等你确认"})
            raise
        except Exception as exc:  # noqa: BLE001
            await self._report({"kind": "tool_end", "id": tid, "ok": False,
                                "ms": int((time.perf_counter() - t0) * 1000),
                                "summary": f"出错：{exc}"[:200]})
            raise
        await self._tool_end(tid, call, result, int((time.perf_counter() - t0) * 1000))
        if call.tool != "run":
            self.uncertain_execution = False
        if call.tool == "run" and result.ok:
            await self._save_checkpoint()
            self.uncertain_execution = False
        if getattr(result, "pending", None) is not None:
            self.uncertain_execution = False
            self._pending = result.pending
            await self._save_checkpoint("paused", pending_call=call)
            raise _CodingPause
        self._pending_call = None
        self._pending_metadata = None
        return result

    # ---------------------------------------------------------- 主流程

    async def run(self, task: str, history: list[dict] | None = None) -> CodingResult:
        if self._workflow is not None:
            raise RuntimeError("当前代码任务尚未结束")
        await self._load_mcp_tools()
        self._workflow = self._run_flow(task, history)
        return await self._drive()

    async def _load_mcp_tools(self) -> None:
        """任务开始时把已配置的 MCP server 探一遍，把工具收进来。

        只探**配置里 enabled 的**，且失败不阻塞任务 —— 没配 MCP 是常态，
        不能因为它让所有代码任务都跑不起来。

        自测里（``WDA_SELFTEST``）直接跳过：自测用假模型跑引擎，
        真去拉 MCP 子进程会挂住整个测试套件，还会留下没人回收的子进程。
        """
        if os.environ.get("WDA_SELFTEST"):
            return
        # >> 用户没点名就别自动拉 MCP <<
        # MCP 是外部子进程：起进程、连管道、可能联网。
        # 「新建一个文件夹」这种请求不该顺带把它们全拉起来。
        # 默认 auto_load=False；要用就在配置里打开，或把具体 server 的 enabled 设 true。
        try:
            from ..config import get_config

            if not getattr(get_config().mcp, "auto_load", False):
                log.info("MCP 自动加载已关闭（mcp.auto_load=false），本次不探测")
                return
        except Exception as exc:  # noqa: BLE001
            log.debug("读取 MCP 开关失败，按关闭处理：%s", exc)
            return
        try:
            from ..mcp import get_manager

            mgr = get_manager()
            servers = [c.name for c in mgr.active()]
            if not servers:
                return
            tools = []
            for name in servers:
                # catalog 而不是 discover：盘上有对得上指纹的清单就直接读，
                # 不为了「让模型看见工具」再拉一次进程。真调用时才懒连接。
                found, err = await mgr.catalog(name)
                if err:
                    log.info("MCP %s 不可用（跳过）：%s", name, err)
                    continue
                tools.extend(found)
            if tools:
                self._mcp_tools = tools
                log.info("MCP 工具已就绪：%d 个（%s）",
                         len(tools), "、".join(sorted({t.server for t in tools})))
        except Exception as exc:  # noqa: BLE001
            log.debug("加载 MCP 工具失败（不影响任务）：%s", exc)

    async def run_tool(self, call) -> CodingResult:
        """直接执行确定的工具调用，不规划、不调用模型或独立评审。"""
        if self._workflow is not None:
            raise RuntimeError("当前代码任务尚未结束")
        self._workflow = self._tool_flow(call)
        return await self._drive()

    async def _tool_flow(self, call):
        steps: list[str] = []
        vout = ""
        executed = False

        def step(message: str) -> None:
            steps.append(message)
            self.on_step(message)
            log.info("coding | %s", message)

        def paused():
            step("等待确认：" + self._pending.action)
            summary = str(self._pending.prompt())
            if executed:
                summary = "恢复已执行，验证未完成。\n" + summary
            return CodingResult(False, summary, list(steps), list(self.box.touched),
                                effort=self.effort, verify_status="incomplete",
                                pending=self._pending)

        # 无版本 diff 固定为当前历史的最新记录，而不是新 ToolBox 的空 touched。
        if call.tool == "diff" and not call.get("version"):
            from .tools import ToolCall
            try:
                records = await asyncio.to_thread(self.box.history.records)
            except (ValueError, OSError) as exc:
                yield CodingResult(False, str(exc), effort=self.effort)
                return
            if not records:
                yield CodingResult(False, "暂无版本记录，无法查看 diff。", effort=self.effort)
                return
            call = ToolCall("diff", {**call.args, "version": records[-1]["version"]})

        while True:
            try:
                result = await self._dispatch_confirmable(call)
                break
            except _CodingPause:
                yield paused()
                self._pending = None
                self._pending_call = None

        # >> 这里原来是 `{call.tool} → ok`，只有工具名 <<
        # 用户要的是 WorkBuddy 那种：改了哪个文件、加了几行、删了几行。
        # 光有工具名没法判断 —— 「edit → ok」可能是改了 2 行，
        # 也可能把整个项目重写了。这是用户明确提过三次的需求。
        touched = list(self.box.touched)
        step(_describe_call(call, result, self.box))
        if call.tool in {"history", "diff"}:
            yield CodingResult(result.ok, result.text, steps, effort=self.effort)
            return
        if not touched:
            # 无需恢复不等于通过验证，不给未验证的恢复盖完成章。
            yield CodingResult(False if call.tool == "restore" else result.ok,
                               result.text, steps, effort=self.effort)
            return

        executed = True
        step("跑验证")
        self._verify_state = None
        while True:
            try:
                verified, vout = await self._verify()
                break
            except _CodingPause:
                yield paused()
                self._pending = None
                self._pending_call = None
        step("验证通过" if verified else "验证未通过或未完成")
        summary = result.text
        if not verified:
            label = "验证未完成" if self.verify_status == "incomplete" else "验证未通过"
            summary += f"\n恢复已执行，但{label}，不能报告完成。" if call.tool == "restore" else f"\n改动已执行，但{label}。"
        yield CodingResult(result.ok and verified, summary, steps, touched,
                           verified=verified, verify_output=vout, effort=self.effort,
                           verify_status=self.verify_status)

    async def _run_flow(self, task: str, history: list[dict] | None = None,
                        resume_state=None):
        t0 = time.perf_counter()
        steps: list[str] = []
        # 子任务的工作目录是硬边界：``cwd`` 给了就必须落在里面。
        # 只把目录写进提示词是「建议」，写进这里是「拒绝」。
        if self.confine_root:
            try:
                Path(self.ws.root).resolve().relative_to(Path(self.confine_root).resolve())
            except ValueError:
                yield CodingResult(
                    False,
                    f"子任务工作目录受限：只允许在 {self.confine_root} 之内，"
                    f"实际选择的是 {self.ws.root}。",
                    effort=self.effort,
                )
                return
        if resume_state is not None:
            self._restore_checkpoint_state(resume_state)
        self.task = task
        self.history = list(history or [])[-6:]
        if resume_state and resume_state.get("uncertain_execution"):
            yield CodingResult(False, "上次操作的执行结果不确定，请人工核实；不会自动执行。",
                               effort=self.effort)
            return
        if resume_state is None:
            self.repo = self.plan = self.done_summary = self.last_err = ""
            self._segment_file_read_base = 0
            self.msgs = [*self.history, {"role": "user", "content": f"任务：{task}"}]
            self.turns = self.repair_rounds = 0
            self.completed_by_model = self.budget_exhausted = False
            self.uncertain_execution = False
            self.verify_output = ""
            self.phase = "scan"

        def step(s: str) -> None:
            steps.append(s)
            self._steps.append(s)
            self.on_step(s)
            log.info("coding | %s", s)

        turns = self.turns
        run_turns = 0 if resume_state is not None else self.turns
        self.run_turns = run_turns
        if resume_state is not None:
            self.budget_exhausted = False
            self._segment_file_read_base = self._file_reads
            if self.last_err:
                self.msgs.append({"role": "user", "content": self._resume_context() +
                                 "\n这是恢复段，请重新确认当前任务是否已完成；不要仅依据旧的失败结论调用 done。"})
        vout = self.verify_output if resume_state else ""

        def paused(pending):
            step("等待确认：" + pending.action)
            return CodingResult(False, str(pending.prompt()), list(steps),
                                list(self.box.touched), turns, False, vout,
                                self.effort, "incomplete", pending)

        self._paused_result = paused
        #: 连续几次「调 done 但没验证/没读」。
        #: 上限 3 是有意的：第 3 次还这样，说明它不是忘了而是不会，
        #: 再耗下去只是浪费轮次 —— 如实标未完成更有用。
        done_attempts = 0
        if resume_state is None:
            repo = self.repo = await asyncio.to_thread(self.ws.repo_map)
            scanned = await asyncio.to_thread(self.ws.scan)
            step(f"看清项目：{self.ws.root.name}（{len(scanned.files)} 个文件）")
            self.phase = "plan"
            await self._save_checkpoint()

            # ---------------- 1. 规划（max 档出多个候选再选）
            plan = self.plan = await self._make_plan(task, repo)
            if plan:
                step("定好方案")
            else:
                step("跳过规划，直接动手")
            await self._save_checkpoint()
        else:
            repo, plan = self.repo, self.plan
            step("从检查点恢复任务，保留原方案与工具结果")

        # ---------------- 2. 实现循环
        tool_spec = TOOL_SPEC
        mcp_spec = self._mcp_prompt_block()
        if self.employee_id:
            from ..preamble import employee_block

            staff = employee_block(self.employee_id, task)
            if staff:
                self.profile = (self.profile + "\n\n" + staff) if self.profile else staff
            allowed_names = set()
            try:
                from ..toolkit import _employee_tool_policy

                _, local_allowed, _ = _employee_tool_policy(self.employee_id)
                if local_allowed is not None and "read_text_file" in local_allowed:
                    allowed_names = {
                        "list_files", "read_file", "grep", "symbols", "find_files",
                        "history", "diff", "edit_file", "apply_patch", "write_file",
                        "delete_file", "restore", "run", "done",
                    }
            except Exception as exc:  # noqa: BLE001
                log.warning("代码岗位工具权限加载失败：%s", exc)
            if self.employee_id and not allowed_names:
                tool_spec = "当前数字员工没有可用的代码工具，只能说明权限不足，禁止手写调用工具。"
            elif allowed_names:
                from .tools import tool_schemas

                visible = tool_schemas(names=sorted(allowed_names))
                names = [str((x.get("function") or {}).get("name") or "") for x in visible]
                tool_spec = "\n".join(
                    ["## 当前岗位可用代码工具", ""]
                    + [f"- `{name}`" for name in names if name]
                )
        system = prompts.build_system(repo, tool_spec, extra=(
            f"## 已定方案\n\n{plan}" if plan else ""), profile=self.profile,
            mcp_spec=mcp_spec)

        msgs: list[dict] = list(self.msgs) if resume_state is not None else []
        if resume_state is None:
            if history:
                msgs.extend(history[-6:])
            msgs.append({"role": "user", "content": f"任务：{task}"})

        touched = self.box.touched
        done_summary = self.done_summary
        turns = self.turns
        last_err = self.last_err
        model_failed = False
        completed_by_model = self.completed_by_model
        budget_exhausted = self.budget_exhausted
        repair_rounds = self.repair_rounds
        max_repairs = 2
        replay = None
        persisted_call = resume_state.get("pending_call") if resume_state else None
        if persisted_call:
            mismatch = self._check_pending_snapshot(resume_state.get("pending_metadata"))
            if mismatch:
                self.last_err = mismatch
                self.phase = "implement"
                yield CodingResult(False, mismatch, list(steps), list(touched), turns,
                                   False, "", self.effort, "incomplete", None,
                                   resume_hint="待确认操作被拒绝，不会自动重放；请重新让模型提出操作。")
                return
            msgs.append({"role": "user", "content": "上次待确认操作没有复用旧授权。请重新提出并等待新的安全确认，不要自动重放。"})
        resume_verify = bool(resume_state and self.phase in {"verify", "review"}
                             and not replay)
        resume_repair = bool(resume_state and self.phase in {"repair", "review_fix"})
        self._sync_flow_state(locals())

        while replay or (not resume_verify and (not completed_by_model or resume_repair)
                         and run_turns < self.cfg["turns"]):
            if len(msgs) > 30:
                omitted = len(msgs) - 22
                msgs = (
                    msgs[:2]
                    + [{"role": "system", "content": self._resume_context() +
                       f"\n已压缩 {omitted} 条较早上下文；保留任务目标、改动文件、最近工具结果和验证证据。"}]
                    + msgs[-20:]
                )
            if replay:
                from .tools import ToolCall
                call = ToolCall(replay["tool"], dict(replay["args"]))
                text = json.dumps({"tool": call.tool, **call.args}, ensure_ascii=False)
                replay = None
            else:
                turns += 1
                run_turns += 1
                self.run_turns = run_turns
                self.phase = "implement"
                self._sync_flow_state(locals())
                await self._save_checkpoint()
                try:
                    reply = await self.ai.chat(
                        [{"role": "system", "content": system}, *msgs],
                        temperature=0.15, max_tokens=4096,
                        tools=self._tools_spec() or None,
                    )
                except Exception as exc:  # noqa: BLE001
                    last_err = f"模型调用失败：{exc}"
                    model_failed = True
                    break

                text = (reply.text or "").strip()
                # 原生 tool_calls 优先；没有就退回"提示词里输出 JSON"那套。
                call = self._call_from_result(reply) or parse_tool_call(text)
                # >> 记一笔模型到底给了什么 <<
                # 「模型没调工具」有两种完全不同的原因：它不想调（提示词/任务问题），
                # 还是它调了但被解析丢了（协议问题）。两者修法不一样，
                # 而过程面板上看起来一模一样 —— 不记这一笔就只能靠猜。
                log.debug("第 %d 轮：原生 tool_calls %d 个，解析出的调用 %s，文本 %d 字",
                          run_turns, len(getattr(reply, "tool_calls", None) or []),
                          call.tool if call else "无", len(text))

            if call is None:
                # 模型在说话而不是用工具。让它继续，但把话记下来：
                # 有些任务它确实只需要回答，不需要改文件。
                msgs.append({"role": "assistant", "content": text[:2000]})
                msgs.append({"role": "user", "content":
                             "如果要改代码，请用工具（输出 JSON）。"
                             "如果已经做完且验证过了，调 done。"})
                done_summary = text[:400]
                # 兜底：模型一直说话不动手，6 轮后放它走（防空转烧钱）。
                # **判据里必须有 MCP 写出** —— 实测踩过：模型用 MCP 建了目录、
                # 写了文件，全在沙箱之外，touched 一直空，
                # 于是这条兜底在第 6 轮把一个正在干活的流程掐了，
                # 最后报「coding-not-done」，而磁盘上其实已经有东西了。
                if run_turns >= 6 and not touched and not self._mcp_written:
                    completed_by_model = True
                    break
                continue

            if call.tool == "done":
                # >> 这里第一版写成「碰过文件但没验证过就拦住」，是错的 <<
                # 它把**正常流程也拦了**：修复轮里模型改完就说 done，
                # 然后流程才去验证（engine.py 1105 之后）。
                # 「先 done 再验证」是这个引擎的设计，不是模型的错。
                #
                # 真正要拦的是另一种情况：**整个流程都要结束了，
                # 却从来没跑过一次验证**。那个判断在末尾
                # （`ok = touched and verified and ...`）已经做了。
                #
                # 所以这里只需要拦「什么都没做就说完成」——
                # 那是纯粹的谎：没改文件、没跑命令、也没读文件。
                #
                # 判断依据：**有没有任何有效动作**
                #   · 改过文件       → 有实质工作
                #   · 跑过验证命令   → 有实质工作
                #   · 读过文件       → 只读任务，合理
                #   · MCP 写出过东西 → 有实质工作（实测踩过这个坑：
                #     模型用 mcp__自检__write_file 真写了文件，
                #     但那些文件不在沙箱账本里，三处判定都说它什么都没干）
                # 三样都没有 → 它在编。
                did_work = bool(self.box.touched) or bool(self._verify_state) \
                    or self._file_reads > 0 or bool(self._mcp_written)
                if not did_work:
                    done_attempts += 1
                    step(f"它说完成了，但**什么都没做**（第 {done_attempts} 次）。"
                         f"既没改文件、没跑命令，也没读文件。")
                    if done_attempts >= 3:
                        completed_by_model = False
                        done_summary = ((done_summary + "\n") if done_summary else "") + (
                            "【未完成】它三次声称完成，但从未改文件、跑命令或读文件，"
                            "无法判断任务是否达成。")
                        step("三次都没做任何事，如实标记未完成")
                        break
                    msgs.append({
                        "role": "user",
                        "content": (
                            "你调了 done，但你**什么都没做**：\n"
                            "  · 没改任何文件\n"
                            "  · 没跑过任何命令\n"
                            "  · 没读过任何文件\n\n"
                            "先看清楚再动手：read_file 看要改的地方，"
                            "改完用 run 跑一次验证。"
                            "如果你判断这个任务确实不需要动代码（比如只是回答问题），"
                            "也请**先读一遍相关文件**再回答 —— "
                            "凭猜测给的答案不可信。"),
                    })
                    continue

                done_summary = str(call.get("summary", "") or done_summary)
                completed_by_model = True
                step("说完成了")
                break

            self._sync_flow_state(locals())
            while True:
                try:
                    result = await self._dispatch_confirmable(call)
                    break
                except _CodingPause:
                    yield paused(self._pending)
                    self._pending = None
                    self._pending_call = None

            arg_hint = _brief(call)
            step(f"{call.tool} {arg_hint} → {'ok' if result.ok else '失败'}")
            if not result.ok:
                last_err = result.text

            for f in (result.touched or []):
                # MCP 写的路径是**工作区外的绝对路径**，不能进沙箱账本
                # （touched 要被 _safe_rel / ws.resolve 消费，进绝对路径会炸）。
                # 分流到 _mcp_written，最终在回执里单列一行。
                if _is_external_abs(f):
                    if f not in self._mcp_written:
                        self._mcp_written.append(f)
                elif f not in touched:
                    touched.append(f)

            # 工具结果回传：**原生协议要 assistant(tool_calls) + tool 配对**。
            # 写成 user 消息模型会困惑（它自己上一条明明是函数调用）。
            # 但 assistant 消息会被检查点截断保存，这里要保证 tool_calls 不丢。
            assistant_msg: dict = {"role": "assistant", "content": text[:2000] or None}
            native_calls = getattr(reply, "tool_calls", None) or []
            if native_calls:
                assistant_msg["tool_calls"] = [
                    {"id": tc.get("id") or f"call_{i}",
                     "type": "function",
                     "function": {"name": tc.get("name", ""),
                                  "arguments": json.dumps(tc.get("args", {}), ensure_ascii=False)}}
                    for i, tc in enumerate(native_calls)
                ]
            msgs.append(assistant_msg)
            if native_calls:
                # 原生协议：assistant 声明了 tool_calls，就必须逐个用 role=tool 回应
                for i, tc in enumerate(native_calls):
                    msgs.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id") or f"call_{i}",
                        "name": tc.get("name", call.tool),
                        "content": result.text[:4000],
                    })
            else:
                # 文本协议：没有原生调用，用 user 消息把结果递回去
                msgs.append({"role": "user",
                             "content": f"[{call.tool} 结果]\n{result.text[:4000]}"})
            self.phase = "implement"
            self._sync_flow_state(locals())
            await self._save_checkpoint()

        if not completed_by_model and run_turns >= self.cfg["turns"]:
            budget_exhausted = True

        # ---------------- 3. 强制验证（引擎兜底，不信模型自述）
        verified, vout = False, self.verify_output if resume_state else ""
        self._sync_flow_state(locals())
        if touched:
            step("跑验证")
            if not resume_verify:
                self._verify_state = None
            self.phase = "verify"
            self._sync_flow_state(locals())
            await self._save_checkpoint()
            while True:
                try:
                    verified, vout = await self._verify()
                    break
                except _CodingPause:
                    yield paused(self._pending)
                    self._pending = None
            step(f"验证{'通过' if verified else '没通过'}")
            if not verified and vout:
                last_err = vout

            while (not verified and self.verify_status == "failed"
                   and repair_rounds < max_repairs and not model_failed):
                repair_rounds += 1
                self.repair_rounds = repair_rounds
                self.phase = "repair"
                step(f"验证失败，开始第 {repair_rounds} 轮修复")
                msgs.append({"role": "user", "content":
                    "验证没有通过。下面是引擎真实输出，请先定位根因，再用工具修复；"
                    "不要只解释。修复后继续调用工具，最后再调 done。\n\n"
                    + vout[:6000]})
                repaired = False
                repair_done = False
                for _ in range(8):
                    if len(msgs) > 30:
                        omitted = len(msgs) - 22
                        msgs = (
                            msgs[:2]
                            + [{"role": "system", "content":
                               f"已压缩 {omitted} 条较早上下文；保留任务目标、改动文件、最近工具结果和验证证据。"}]
                            + msgs[-20:]
                        )
                    turns += 1
                    run_turns += 1
                    self.run_turns = run_turns
                    if run_turns >= self.cfg["turns"]:
                        budget_exhausted = True
                        break
                    self.phase = "repair"
                    self._sync_flow_state(locals())
                    await self._save_checkpoint()
                    try:
                        reply = await self.ai.chat(
                            [{"role": "system", "content": system}, *msgs],
                            temperature=0.15, max_tokens=4096)
                    except Exception as exc:
                        last_err = f"修复模型调用失败：{exc}"
                        model_failed = True
                        break
                    repair_text = (reply.text or "").strip()
                    repair_call = parse_tool_call(repair_text)
                    if repair_call is None:
                        msgs.append({"role": "assistant", "content": repair_text[:2000]})
                        msgs.append({"role": "user", "content": "请用工具修复验证报错，不要只给说明。"})
                        continue
                    if repair_call.tool == "done":
                        done_summary = str(repair_call.get("summary", "") or done_summary)
                        repair_done = True
                        break
                    self._sync_flow_state(locals())
                    while True:
                        try:
                            repair_result = await self._dispatch_confirmable(repair_call)
                            break
                        except _CodingPause:
                            yield paused(self._pending)
                            self._pending = None
                    step(f"修复 {repair_call.tool} → {'ok' if repair_result.ok else '失败'}")
                    changed = bool(repair_result.touched)
                    repaired = repaired or changed
                    for f in (repair_result.touched or []):
                        if f not in touched:
                            touched.append(f)
                    msgs.append({"role": "assistant", "content": repair_text[:2000]})
                    msgs.append({"role": "user", "content":
                                 f"[{repair_call.tool} 结果]\n{repair_result.text[:4000]}"})
                    self.phase = "repair"
                    self._sync_flow_state(locals())
                    await self._save_checkpoint()
                    # 读取、搜索、列目录等成功不代表已经修复；必须允许
                    # 模型继续读上下文、再编辑，直到 done 或本轮预算耗尽。
                if budget_exhausted or model_failed:
                    break
                if repaired:
                    self._sync_flow_state(locals())
                    self.phase = "verify"
                    self._verify_state = None
                    await self._save_checkpoint()
                    while True:
                        try:
                            verified, vout = await self._verify()
                            break
                        except _CodingPause:
                            yield paused(self._pending)
                            self._pending = None
                    step(f"修复后验证{'通过' if verified else '没通过'}")
                    last_err = "" if verified else vout
                else:
                    # 模型只解释、只读取或直接 done，都不能伪装成修复成功。
                    if not repair_done:
                        last_err = "验证失败后模型没有执行文件修复"
                    break

        # ---------------- 4. 评审（max 档）
        review_ok, must = True, ""
        if self.cfg["review"] and touched and not model_failed:
            self.phase = "review"
            self._sync_flow_state(locals())
            await self._save_checkpoint()
            step("评审")
            review_ok, must = await self._review(
                task, touched, done_summary, verified, vout,
                self.verify_status)
            self._review_must_fix = must
            if (not review_ok and self.verify_status != "incomplete"
                    and not must.startswith("评审未完成")):
                step(f"评审要求再改：{must[:60]}")
                self._fix_ok = False
                async for fix_pending in self._fix_once_flow(task, msgs, system, must):
                    self._pending = fix_pending
                    yield paused(fix_pending)
                    self._pending = None
                fixed = self._fix_ok
                touched = list(self.box.touched)
                # 修复轮中断也可能已经落盘，必须检查当前文件，不能沿用旧结果。
                self._sync_flow_state(locals())
                self.phase = "verify"
                self._verify_state = None
                await self._save_checkpoint()
                while True:
                    try:
                        verified, vout = await self._verify()
                        break
                    except _CodingPause:
                        yield paused(self._pending)
                        self._pending = None
                step(f"再验证{'通过' if verified else '没通过'}")
                review_ok, must = await self._review(
                    task, touched, done_summary, verified, vout,
                    self.verify_status)
                step(f"重新评审{'通过' if review_ok else '没通过'}")
                if not fixed:
                    review_ok = False
                    must = "修复轮未完成；" + must

        touched = list(self.box.touched)
        mcp_written = list(self._mcp_written)
        # >> 有 MCP 产出但沙箱账本为空，是第三种完成形态 <<
        # 实测踩过：模型用 mcp__自检__write_file 在桌面写了三个文件，
        # 全在工作区之外 → touched 为空 → 上面那个 `not touched`
        # 分支把它判成「只是回答问题」，进而报 coding-not-done，
        # 而磁盘上文件是真的在那儿。
        #
        # 处理：**不算它失败，但也不能给它盖「验证通过」的章** ——
        # 验证器和评审都没见过工作区外的文件，没验证就是没验证。
        # 诚实的说法是：产出在、流程正常收尾、内容未经引擎验证。
        mcp_only = bool(mcp_written) and not touched
        ok = bool(touched and verified and review_ok and completed_by_model
                  and not budget_exhausted and not model_failed)
        if mcp_only:
            ok = bool(completed_by_model and not last_err
                      and not budget_exhausted and not model_failed)
            if ok:
                summary = (done_summary
                           or f"已通过 MCP 写出 {len(mcp_written)} 个文件（引擎未验证）")
        if not touched and not mcp_written:
            # >> 这里原来漏了 completed_by_model，是第二个「说完成就完成」的漏洞 <<
            # 原代码：`ok = bool(done_summary) and not last_err and ...`
            #
            # 后果（演练第 4 步实测）：模型什么都不做、只调 done，
            # 这里就把 ok 算成 True —— 我在 done 分支加的拦截**被这里覆盖**。
            #
            # 只读任务确实可以「不改文件就算完成」（回答问题、分析代码），
            # 但**必须同时满足两条**：
            #   1. 它确实读过文件（不然就是凭猜测回答）
            #   2. 它是被流程正常判定为完成的（不是绕过 done 检查）
            # 少一条都不能算完成。
            ok = bool(done_summary) and completed_by_model \
                and not last_err and not budget_exhausted and not model_failed
            if not completed_by_model and not last_err:
                last_err = ("它没有真正完成任务：既没改文件也没读过文件，"
                            "不能凭猜测宣布完成")

        if touched and verified and not completed_by_model and not last_err:
            last_err = "模型没有明确调 done，不能判定任务完成"
        elif touched and verified and budget_exhausted and not last_err:
            last_err = "任务轮数已耗尽，不能判定任务完成"
        # mcp_only 的文案在上面已经定好了（说明是 MCP 产出、未验证），
        # 这里别用通用文案把它冲掉 —— 用户要看的就是「东西写在哪、验没验」。
        if mcp_only:
            summary = summary or f"已通过 MCP 写出 {len(mcp_written)} 个文件（引擎未验证）"
            if not ok and last_err:
                summary = f"未完成：{last_err[:160]}"
        else:
            summary = done_summary or ("改完了" if ok else "没能完成")
            if touched and not verified:
                label = ("验证未完成（不能判定代码改坏）"
                         if self.verify_status == "incomplete" else "没通过验证")
                summary = f"改动已保留，但**{label}**：{vout[:120]}"
            elif not review_ok:
                summary = f"评审未通过：{must[:160]}"
            elif not ok and last_err:
                summary = f"未完成：{last_err[:160]}"

        self.last_err = "" if ok else last_err
        self.phase = "done"
        self._sync_flow_state(locals())
        log.info("coding 结束：%s（%.1fs，%d 轮）", "成功" if ok else "失败",
                 time.perf_counter() - t0, turns)
        yield CodingResult(ok, summary, steps, touched, turns,
                           verified, vout, self.effort, self.verify_status,
                           external=mcp_written)

    # ---------------------------------------------------------- 规划

    async def _make_plan(self, task: str, repo: str) -> str:
        n = self.cfg["plan"]
        prompt = f"## 项目结构\n\n{repo}\n\n## 任务\n\n{task}\n\n请给出方案。"

        if n <= 1:
            try:
                r = await self.ai.chat(
                    [{"role": "system", "content": prompts.PLANNER},
                     {"role": "user", "content": prompt}],
                    temperature=0.3, max_tokens=1200)
                return (r.text or "").strip()
            except Exception as exc:  # noqa: BLE001
                log.warning("规划失败（继续做）：%s", exc)
                return ""

        # ---- 多候选：同一个需求出 N 个方案，再让模型选最稳的
        # 这是最划算的算力投入 —— 规划错了后面全错。
        drafts = await asyncio.gather(*[
            self.ai.chat(
                [{"role": "system", "content": prompts.PLANNER},
                 {"role": "user", "content": prompt + f"\n（第 {i + 1} 种思路，换个角度想）"}],
                temperature=0.3 + i * 0.25, max_tokens=1200)
            for i in range(n)
        ], return_exceptions=True)

        texts = []
        for d in drafts:
            if isinstance(d, Exception):
                continue
            if d.text and d.text.strip():
                texts.append(d.text.strip())
        if not drafts or not texts:
            return ""
        if len(texts) == 1:
            return texts[0]

        pick = "\n\n".join(f"### 方案 {i + 1}\n\n{t}" for i, t in enumerate(texts))
        try:
            r = await self.ai.chat(
                [{"role": "system", "content":
                  "你是资深工程师。下面是同一任务的三份方案。"
                  "挑出最稳的一份，并指出要不要合并其他方案的某一点。"
                  "只输出最终采用的方案（可含合并），不要评论哪个是谁写的。"},
                 {"role": "user", "content": pick}],
                temperature=0.1, max_tokens=1400)
            return (r.text or "").strip() or texts[0]
        except Exception as exc:  # noqa: BLE001
            log.warning("方案评选失败，用第一份：%s", exc)
            return texts[0]

    # ---------------------------------------------------------- 原生工具调用

    def _mcp_prompt_block(self) -> str:
        """把已连上的 MCP 工具写成一段给模型看的文字说明。

        为什么不能只靠 function calling 的 schema：
        实测过（2026-10-17），schema 里带了 7 个 ``mcp__自检__*`` 工具，
        模型全程只调 ``list_files``，一次 MCP 都没碰。
        原因是本地工具在 TOOL_SPEC 里有详细说明，MCP 工具只有机器读的 schema，
        模型自然偏向「说明得全的那个」。
        """
        tools = list(self._mcp_tools)
        if not tools:
            return ""
        by_server: dict[str, list] = {}
        for t in tools:
            by_server.setdefault(t.server, []).append(t)
        lines = [
            "## MCP 工具（来自已连上的外部 server）",
            "",
            "下面这些工具由独立的 MCP 进程提供，**调用会真的在电脑上执行**：",
            "",
        ]
        for server, items in by_server.items():
            lines.append(f"### server：{server}")
            for t in items:
                desc = (t.description or "").strip().splitlines()
                first = desc[0] if desc else "（无说明）"
                lines.append(f"- `{t.qualified_name}`：{first}")
            lines.append("")
        lines += [
            "怎么选：能用 MCP 工具就别用本地工具绕（本地工具只能改**本工作区内**的"
            "文件；要建目录、写新项目文件，优先用 MCP 的文件类工具）。",
            "两者都做不了时才停下来说明原因，不要反复问用户同一个问题。",
        ]
        return "\n".join(lines)

    def _tools_spec(self) -> list[dict] | None:
        """给模型的 function calling 规格：本地工具 + 已连上的 MCP 工具。

        端点不支持时返回 None，这时提示词里的 TOOL_SPEC 接管 —— 两条路都不断。
        MCP 工具**只报已连接过的**：没连的不自动去连（启动就全连会拖慢双击启动），
        等模型真要用时再现连。
        数字员工模式下还要在 coding 专用工具域做一次白名单过滤，不能只过滤普通聊天工具。
        """
        if getattr(self.ai, "_tools_unsupported", False):
            return None
        try:
            from .tools import tool_schemas

            allowed = None
            mcp_allowed = None
            if self.employee_id:
                from ..toolkit import _employee_tool_policy

                _, local_allowed, mcp_allowed = _employee_tool_policy(self.employee_id)
                if local_allowed is not None:
                    # coding 专用工具名与普通工具名不同；岗位至少必须是 coding，
                    # 其余岗位在 handler 入口已经拒绝，保持这里再收一层防线。
                    allowed = {
                        "list_files", "read_file", "grep", "symbols", "find_files",
                        "history", "diff", "edit_file", "apply_patch", "write_file",
                        "delete_file", "restore", "run", "done",
                    } if "read_text_file" in local_allowed else set()
            spec = list(tool_schemas(names=sorted(allowed) if allowed is not None else None))
        except Exception as exc:  # noqa: BLE001
            log.debug("生成工具 schema 失败：%s", exc)
            return None

        mcp_tools = list(self._mcp_tools)
        if self.employee_id and mcp_allowed is not None:
            mcp_tools = [t for t in mcp_tools if t.qualified_name in mcp_allowed]
        if mcp_tools:
            spec.extend(t.to_schema() for t in mcp_tools)
        return spec

    @staticmethod
    def _call_from_result(reply) -> "ToolCall | None":
        """把接口返回的原生 tool_calls 转成内部的 ToolCall。

        一条响应里多个调用时取第一个 —— 引擎本来就是一轮跑一个工具的循环，
        剩下的会被下一轮自然覆盖（参数原样带回去，模型能看到）。
        """
        try:
            calls = getattr(reply, "tool_calls", None) or []
            if not calls:
                return None
            first = calls[0]
            name = str(first.get("name") or "")
            if not name:
                return None
            args = first.get("args")
            if not isinstance(args, dict):
                args = {}
            from .tools import ToolCall

            return ToolCall(name, args)
        except Exception as exc:  # noqa: BLE001
            log.debug("解析原生 tool_calls 失败：%s", exc)
            return None

    # ---------------------------------------------------------- 验证

    async def _dispatch(self, call):
        from .tools import ToolResult

        # MCP 工具（mcp__<server>__<tool>）：转给对应 server 子进程执行。
        # 放在最前面 —— 本地工具名不会以 mcp__ 开头，不会误伤。
        if call.tool.startswith("mcp__"):
            if self.employee_id:
                from ..toolkit import _employee_tool_policy

                _, _, allowed_mcp = _employee_tool_policy(self.employee_id)
                if allowed_mcp is not None and call.tool not in allowed_mcp:
                    return ToolResult(False, f"当前数字员工没有权限调用 {call.tool}。")
            return await self._dispatch_mcp(call)

        if self.employee_id:
            from ..toolkit import _employee_tool_policy

            _, local_allowed, _ = _employee_tool_policy(self.employee_id)
            coding_tools = {
                "list_files", "read_file", "grep", "symbols", "find_files",
                "history", "diff", "edit_file", "apply_patch", "write_file",
                "delete_file", "restore", "run", "done",
            }
            if local_allowed is not None and (
                "read_text_file" not in local_allowed or call.tool not in coding_tools
            ):
                return ToolResult(False, f"当前数字员工没有权限调用 {call.tool}。")

        if call.tool == "read_file":
            if self._file_reads - self._segment_file_read_base >= self.max_file_reads:
                return ToolResult(False, "本恢复段读文件次数到上限了，本次未读取。")
            self._file_reads += 1
        return await self.box.run(call)

    async def _dispatch_mcp(self, call):
        """执行一个 MCP 工具。

        **必须有超时兜底**：MCP server 是第三方进程，卡住不能拖死整个任务。
        失败是业务结果不是程序错误 —— 一律返回 ToolResult，不往上抛。
        """
        from .tools import ToolResult

        from ..mcp import get_manager

        args = {k: v for k, v in (call.args or {}).items() if not k.startswith("_")}
        try:
            ok, text = await asyncio.wait_for(
                get_manager().call(call.tool, args), timeout=180.0)
        except asyncio.TimeoutError:
            return ToolResult(False, f"MCP 工具 {call.tool} 超时（180 秒），已放弃。")
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, f"MCP 工具 {call.tool} 出错：{exc}")

        written = _mcp_written_paths(call, text) if ok else []
        return ToolResult(bool(ok), text or "(空结果)", touched=written)

    def _invalidate_bytecode(self) -> None:
        for rel in list(getattr(self.box, "touched", []) or []):
            path = self.ws.root / str(rel)
            if path.suffix.lower() != ".py":
                continue
            cache = path.parent / "__pycache__"
            if cache.is_dir():
                for compiled in cache.glob(path.stem + ".*.pyc"):
                    compiled.unlink(missing_ok=True)
            path.with_suffix(".pyc").unlink(missing_ok=True)

    async def _verify(self) -> tuple[bool, str]:
        """执行所有可用验证；环境不足和未覆盖源码均不能伪装成通过。"""
        self.phase = "verify"
        self.verify_status = "incomplete"
        if self.executor is None:
            self.verify_output = "验证未完成：没有命令执行器"
            await self._save_checkpoint()
            return False, self.verify_output
        await asyncio.to_thread(self._invalidate_bytecode)

        state = self._verify_state
        if state is not None and "fingerprint" in state:
            current_fp = await self._fingerprint()
            if current_fp != state.get("fingerprint"):
                self._verify_state = None
                self.verify_status = "not_run"
                self.verify_output = "验证依赖已变化，验证游标已清除，将全部重验。"
                state = None
        if state is None:
            try:
                cmds = await asyncio.to_thread(self._detect_verify_cmds)
            except (ValueError, OSError) as exc:
                self.verify_output = f"验证未完成：{exc}"
                await self._save_checkpoint()
                return False, self.verify_output
            if not cmds:
                detail = ""
                if self._verify_uncovered:
                    detail = "；未覆盖源码：" + "、".join(self._verify_uncovered)
                self.verify_output = (
                    "验证未完成：没有可用的验证命令（未覆盖源码没有可用验证器）" + detail
                    if self._verify_uncovered else "验证未完成：没有可用的验证命令")
                await self._save_checkpoint()
                return False, self.verify_output
            state = self._verify_state = {
                "cmds": cmds, "index": 0, "outputs": [],
                "environment_failed": False, "failed": False,
                "fingerprint": await self._fingerprint(),
            }

        cmds = state["cmds"]
        outputs = state["outputs"]
        while state["index"] < len(cmds):
            cmd = cmds[state["index"]]
            self.phase = "verify"
            await self._save_checkpoint()
            tid = await self._tool_begin(ToolCall(tool="project.verify", args={}))
            t0 = time.perf_counter()
            try:
                rc, out = await self._safe_exec(cmd, str(self.ws.root))
            except (asyncio.CancelledError, _CodingPause) as exc:
                await self._report({"kind": "tool_end", "id": tid, "ok": False,
                                    "status": "cancelled" if isinstance(exc, asyncio.CancelledError) else "awaiting_confirmation",
                                    "ms": int((time.perf_counter() - t0) * 1000)})
                raise
            await self._report({"kind": "tool_end", "id": tid, "name": "project.verify", "ok": rc == 0,
                                "status": "timeout" if rc == 124 else "", "summary": f"退出码 {rc}",
                                "ms": int((time.perf_counter() - t0) * 1000)})
            evidence = (out or "").strip()
            if len(evidence) > 2000:
                evidence = "…（保留尾部错误证据）\n" + evidence[-2000:]
            outputs.append(f"$ {cmd}\n退出码 {rc}\n{evidence}")
            state["index"] += 1
            state["fingerprint"] = await self._fingerprint()
            if rc == 0:
                self.verify_output = "\n\n".join(outputs)
                await self._save_checkpoint()
                continue
            env_failure = (rc in (124, 125, 126, 127)
                           or (rc == 5 and "pytest" in cmd)
                           or _looks_like_env_failure(out))
            if env_failure:
                state["environment_failed"] = True
                outputs.append(
                    "验证未完成：**工具或依赖没装**（不是代码逻辑问题）。"
                    "不能据此判定代码改坏，继续执行其他可用验证。\n"
                    "如果确实缺工具，如实告诉用户缺什么，不要用改代码来绕过。"
                )
            else:
                state["failed"] = True
                outputs.append(
                    "验证失败：这是**本次改动的问题**，需要修复。\n"
                    "保留该命令的真实退出码和尾部输出证据。\n"
                    "注意：路径写错、文件被其他程序占用、目录不存在，"
                    "都会以「Permission denied / 拒绝访问」的样子出现 —— "
                    "**这是代码问题，不是环境问题**，该改路径就改路径。"
                )
            self.verify_output = "\n\n".join(outputs)
            await self._save_checkpoint()

        if state["failed"]:
            self.verify_status = "failed"
        elif state["environment_failed"] or self._verify_uncovered:
            self.verify_status = "incomplete"
        else:
            self.verify_status = "passed"
        if self._verify_uncovered:
            outputs.append("验证未完成：未覆盖源码：" + "、".join(self._verify_uncovered))
        elif self.verify_status == "passed":
            outputs.append("所列检查通过；语法检查不等于测试通过。")
        result = self.verify_output = "\n\n".join(outputs)
        self._verify_state = None
        await self._save_checkpoint()
        return self.verify_status == "passed", result

    def _syntax_cmds(self, files: list[str] | None = None) -> list[str]:
        """单文件语法检查。没有可用检查器的一律归 uncovered，不假装验过。

        语言支持与工具探测都在 ``verify.py`` 里 —— 主循环不认具体语言，
        这样加一种语言不用碰这个方法。
        """
        cmds = []
        for rel in self.box.touched if files is None else files:
            p = self.ws.resolve(rel)
            if not p.exists():
                continue
            cmd, reason = verify.check_for(rel, self.ws.root)
            if cmd:
                cmds.append(cmd)
            elif reason and rel not in self._verify_uncovered:
                self._verify_uncovered.append(f"{rel}（{reason}）")
        return cmds

    def _detect_verify_cmds(self) -> list[str]:
        root = self.ws.root
        touched = list(self.box.touched)
        cmds = []
        covered: set[str] = set()
        self._verify_uncovered.clear()
        exts = {Path(r).suffix.lower() for r in touched}
        package_scripts = verify.read_package_scripts(root)

        # ---- 1. 项目级构建检查（真验证：go build / cargo check / mvn compile）
        build, build_cov = verify.build_cmds(root, touched, package_scripts)
        cmds.extend(build)
        covered |= build_cov

        # ---- 2. 测试
        if ".py" in exts and ".py" not in covered:
            tests = any(Path(f.rel).name.startswith("test_") or Path(f.rel).name.endswith("_test.py")
                        for f in self.ws.scan(force=True).files if f.rel.endswith(".py"))
            if (root / "pytest.ini").is_file() or tests:
                cmds.append("python -m pytest -q --no-header -x")
                covered.add(".py")

        web_suffixes = {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"}

        tsc = verify.ts_check_cmd(root)
        if tsc and (exts & {".ts", ".tsx", ".jsx"}):
            cmds.append(tsc)
            covered |= exts & {".ts", ".tsx", ".jsx"}

        script_name = next((name for name in ("typecheck", "check", "build", "test")
                            if isinstance(package_scripts.get(name), str)
                            and package_scripts[name].strip()), None)
        already_web = bool(exts & web_suffixes) and bool(covered & web_suffixes)
        if (script_name and not already_web and exts & web_suffixes
                and (script_name == "test" or exts & {".ts", ".tsx", ".jsx"})):
            cmds.append("npm test --silent" if script_name == "test"
                        else f"npm run {script_name} --silent")
            covered |= exts & web_suffixes

        # ---- 3. lint 层：语法之外的真错（未定义变量、未使用导入、类型不匹配）
        lint, lint_cov = verify.lint_cmds(root, exts, package_scripts)
        cmds.extend(lint)
        covered |= lint_cov

        # ---- 4. 兜底：没被上面任何一项覆盖的，走单文件语法检查
        for rel in touched:
            if Path(rel).suffix.lower() in covered:
                continue
            cmds.extend(self._syntax_cmds([rel]))
        return cmds

    async def _safe_exec(self, command: str, cwd: str) -> tuple[int, str]:
        """跑一条命令。同步/异步的执行器都接。

        两件必须做的事：

        1) **把 `python` / `python3` 换成当前解释器**。
           PATH 里的 `python` 很可能不是这个项目用的那个 ——
           有 venv 的项目会被系统 Python 拿去验证，
           报出来的是「pytest 不是内部或外部命令」这种莫名其妙的错。
           Agent 要验证的是**这个项目**，就得用它自己的解释器。

        2) **cwd 必须落在目标项目里**。第一版给的是 `"."`，
           结果是**在 Agent 自己的目录里验证**：pytest 收集不到测试、
           退出码 5，于是报「验证没通过」，模型接着去改本来是对的代码。
           一个目录问题被误诊成代码问题，越改越糟。

        3) 同步和异步的执行器都接。生产注入的是 async（要 await 安全闸门），
           自测里用同步 subprocess 更直接。早期版本只有 `await`，
           传同步函数会报「object tuple can't be used in 'await' expression」,
           而且发生在验证这一步，看起来像「项目测试自己挂了」，很误导。
        """
        import inspect
        import sys as _sys

        def prepare():
            workdir = Path(cwd)
            if not workdir.is_absolute() or not workdir.is_dir():
                raise ValueError("命令 cwd 必须是存在的绝对目录")
            workdir.resolve().relative_to(self.ws.root)
            candidates = [self.ws.root / ".venv" / "Scripts" / "python.exe",
                          self.ws.root / ".venv" / "bin" / "python",
                          self.ws.root / "venv" / "Scripts" / "python.exe",
                          self.ws.root / "venv" / "bin" / "python"]
            exe = next((str(p) for p in candidates if p.is_file()), _sys.executable)
            cmd = _pythonize(command, exe)
            try:
                self.box.authorize("cmd.run", {"command": cmd, "cwd": cwd,
                                               "timeout": self.verify_timeout})
            except Exception as exc:
                from ..security import NeedConfirmError
                if isinstance(exc, NeedConfirmError):
                    self._pending = exc.pending
                    raise _CodingPause from exc
                raise
            return cmd
        try:
            original = command
            command = await asyncio.to_thread(prepare)
            if self.executor is None:
                return 125, "命令执行未完成：没有执行器"
            async def invoke():
                result = (self.executor(command, cwd) if inspect.iscoroutinefunction(self.executor)
                          else await asyncio.to_thread(self.executor, command, cwd))
                if inspect.isawaitable(result):
                    result = await result
                return result
            marker = ("_coding_authorized_call", command, cwd)
            setattr(self.executor, "_coding_authorized_call", marker)
            self.uncertain_execution = True
            try:
                await self._save_checkpoint()
                result = await asyncio.wait_for(invoke(), timeout=self.verify_timeout)
                self.uncertain_execution = False
            finally:
                if getattr(self.executor, "_coding_authorized_call", None) == marker:
                    delattr(self.executor, "_coding_authorized_call")
            if (not isinstance(result, tuple) or len(result) != 2
                    or type(result[0]) is not int or not isinstance(result[1], str)):
                return 125, "命令执行未完成：执行器未返回有效退出码和输出"
            rc, out = result
            # 解释器被换过时，**必须告诉模型**。它看到报错里的路径可能对不上
            # 自己写的命令，不知道就会去改一个本来正确的文件。
            if command != original:
                note = (f"[注意] 引擎把 `python` 换成了项目的解释器：\n"
                        f"        你写的：{original}\n"
                        f"        实跑的：{command}\n"
                        f"        报错里的路径按**实跑的那个**解释。\n")
                out = note + out
            return rc, out
        except asyncio.TimeoutError:
            return 124, "命令执行超时，验证未完成；执行器必须负责终止子进程"
        except _CodingPause:
            self.uncertain_execution = False
            if self.phase not in {"implement", "repair", "review_fix"}:
                self.phase = "verify"
            await self._save_checkpoint("paused")
            raise
        except Exception as exc:  # noqa: BLE001
            from ..security import NeedConfirmError
            if isinstance(exc, NeedConfirmError):
                self._pending = exc.pending
                self.uncertain_execution = False
                self.phase = "verify"
                await self._save_checkpoint("paused")
                raise _CodingPause from exc
            return 125, f"命令执行未完成：{type(exc).__name__}: {exc}"

    async def _run_command(self, call) -> object:
        """注入给 ToolBox 的 run 实现。走安全闸门，不给绕过的余地。"""
        from .tools import ToolResult

        cmd = str(call.get("command", "") or "")
        raw_cwd = str(call.get("cwd", "") or "").strip()
        if not cmd:
            return ToolResult(False, "run 需要 command")
        # 模型给的 cwd 是**相对工作区**的（它不知道绝对路径）。
        # 直接丢给 subprocess 会落在 Agent 自己的目录里 —— 那等于
        # 在错误的项目上跑命令，比不跑还糟。
        if not raw_cwd or raw_cwd in (".", "./"):
            cwd = str(self.ws.root)
        else:
            try:
                cwd = str(await asyncio.to_thread(self.ws.resolve, raw_cwd))
            except ValueError as exc:
                return ToolResult(False, f"拒绝命令 cwd：{exc}")
        rc, out = await self._safe_exec(cmd, cwd)
        body = self.box._clip(out) if out else "（无输出）"
        return ToolResult(rc == 0, f"退出码 {rc}\n{body}")

    # ---------------------------------------------------------- 评审

    async def _review(self, task: str, touched: list[str],
                      summary: str, verified: bool,
                      verify_output: str = "",
                      verify_status: str = "not_run") -> tuple[bool, str]:
        """换个角色审一遍。专找「说了没做」和「引入新问题」。"""
        try:
            diff = await asyncio.to_thread(self.box.diff)
        except Exception as exc:
            return False, f"评审未完成：无法取得完整 diff：{exc}"
        if len(diff) > 120_000:
            return False, "评审未完成：完整 diff 超过评审上限，不能截断后宣称通过"

        verify_conclusion = "通过" if verified else "没通过或未完成"
        verify_body = verify_output[:12000] or "（没有验证输出）"
        payload = (
            f"## 原始需求\n{task}\n\n"
            f"## 改动的文件\n" + "\n".join(f"- {t}" for t in touched) + "\n\n"
            f"## 模型自己的总结\n{summary}\n\n"
            f"## 引擎跑的验证结果\n"
            f"状态：{verify_status}\n"
            f"结论：{verify_conclusion}\n"
            f"实际命令输出：\n{verify_body}\n\n"
            f"## 实际统一差异（完整 diff）\n\n{diff}"
        )

        try:
            r = await self.ai.chat_json(
                [{"role": "system", "content": prompts.REVIEWER},
                 {"role": "user", "content": payload}],
                temperature=0.0)
        except Exception as exc:  # noqa: BLE001
            log.warning("评审调用失败：%s", exc)
            return False, f"评审未完成：调用失败：{exc}"

        if (not isinstance(r, dict) or type(r.get("pass")) is not bool
                or not isinstance(r.get("must_fix"), str)
                or not isinstance(r.get("problems"), list)
                or not all(isinstance(p, str) for p in r["problems"])):
            return False, "评审未完成：返回格式错误"
        return r["pass"], r["must_fix"] or "评审未通过，必须核实并重新评审"

    async def _fix_once(self, task: str, msgs: list[dict], system: str,
                        must_fix: str) -> bool:
        async for _pending in self._fix_once_flow(task, msgs, system, must_fix):
            return False
        return self._fix_ok

    async def _fix_once_flow(self, task: str, msgs: list[dict], system: str,
                             must_fix: str):
        """评审说不行时，给它一次专门的修复机会，确认点暂停在同一栈。"""
        msgs = list(msgs)
        msgs.append({"role": "user", "content":
                     f"[评审意见] {must_fix}\n\n请针对这一点再改一次，改完跑验证。"})
        self._fix_ok = False
        for _ in range(6):
            self.phase = "review_fix"
            self.msgs = msgs
            await self._save_checkpoint()
            try:
                r = await self.ai.chat(
                    [{"role": "system", "content": system}, *msgs],
                    temperature=0.15, max_tokens=4096)
            except Exception:  # noqa: BLE001
                return
            call = parse_tool_call((r.text or "").strip())
            if call is None:
                return
            if call.tool == "done":
                self._fix_ok = True
                return
            while True:
                try:
                    res = await self._dispatch_confirmable(call)
                    break
                except _CodingPause:
                    yield self._pending
                    self._pending = None
                    self._pending_call = None
            msgs.append({"role": "assistant", "content": (r.text or "")[:2000]})
            msgs.append({"role": "user", "content": f"[{call.tool} 结果]\n{res.text[:3000]}"})
            self.msgs = msgs
            await self._save_checkpoint()
        self._fix_ok = True


#: 输出里出现这些，说明**工具/依赖根本没装**，不是代码写错了。
#:
#: 判据收紧过。原来这里混进了 "permission denied" / "拒绝访问"，
#: 但它们在 Windows 上极常见于**路径写错、文件被占用、目录不存在** ——
#: 这三类恰恰是代码错误。命中一次就会置 ``environment_failed``，
#: 于是真 bug 被判成「环境不足，不能据此判定代码改坏」，
#: 配合 `coding/prompts.py` 的「绝对不要改代码」，等于**系统性劝退修复**。
#:
#: 机制意图是对的（别把环境问题当代码改），判据必须能区分这两类。
_ENV_FAIL_SIGNS = (
    # 依赖没装
    "no module named", "modulenotfounderror",
    "cannot find module", "no such file or directory: '",
    # 命令不存在（PATH 上没有）
    "not recognized as an internal", "不是内部或外部命令",
    "command not found", "is not recognized as",
    "不是可运行的程序",
)

#: 「访问不了」这一类**不判为环境问题**。
#:
#: 分界：**命令自己跑起来了，但没拿到它要的东西** —— 那是这次任务的事，
#: 不是机器坏了。典型形态：
#:   - 路径写错（目录不存在）
#:   - 文件被另一个程序占用（Excel 还开着）
#:   - 拼错文件名
#:   - 代码自己写错了路径常量
#: 这几种都**能靠改代码解决**，所以必须当代码失败处理。
#:
#: 唯一例外见 ``_looks_like_env_failure``：如果同一句里
#: **同时**有「命令不存在」的信号，那是 PATH 问题，仍算环境。
_ACCESS_FAIL_SIGNS = (
    "permission denied", "拒绝访问", "access is denied",
    "errno 13", "eacces", "being used by another process",
    "另一个程序正在使用", "文件正在使用",
)


def _looks_like_env_failure(out: str) -> bool:
    """判断验证失败是不是「环境不够」而不是「代码写错」。

    **只认工具/依赖缺失。** 访问类错误（Permission denied 等）不算 ——
    那通常是路径写错、文件被占用或目录不存在，能靠改代码解决。
    """
    low = (out or "").lower()
    # 访问类错误先摘出来：它本身不构成环境判据
    for s in _ACCESS_FAIL_SIGNS:
        if s in low:
            # 但如果同时缺工具，那还是环境问题（例如脚本不可执行且没权限）
            if any(e in low for e in _ENV_FAIL_SIGNS):
                return True
            return False
    return any(s in low for s in _ENV_FAIL_SIGNS)


def _first_error_line(out: str, limit: int = 120) -> str:
    for ln in (out or "").splitlines():
        s = ln.strip()
        if s and not s.startswith("$") and "Traceback" not in s:
            return s[:limit]
    return (out or "").strip()[:limit]


def _brief(call) -> str:
    for k in ("path", "command", "pattern"):
        v = call.get(k)
        if v:
            return str(v)[:48]
    return ""


#: 看着像「写文件」的 MCP 工具名片段。
#: 只认动词+对象这种明确组合，不认 write 这种裸词 ——
#: 通用 server 里 `write_todo` 之类的东西存在，把它算成写文件就是谎报。
_MCP_WRITE_HINT = re.compile(
    r"(?:^|_)(?:write_file|create_file|edit_file|append_file|make_dir|create_dir|"
    r"mkdir|write_text|save_file|delete_file|remove_file)(?:$|_)")


def _is_external_abs(p: str) -> bool:
    """判断一个 touched 条目是不是工作区之外的绝对路径（MCP 写的）。"""
    try:
        return bool(p) and (Path(p).is_absolute() or "\\" in str(p) or ":" in str(p))
    except (OSError, ValueError):
        return False


def _mcp_written_paths(call, text: str) -> list[str]:
    """从一次成功的 MCP 调用里认出它写出去的文件（绝对路径）。

    **为什么需要它**：MCP server 是独立进程，它写出的文件**不进
    `ToolBox.touched`** —— 那是沙箱账本，只记本地工具的改动。
    引擎的完成判定（`ok` 要 `touched` 非空）、`did_work` 判定、
    以及「6 轮没动就收工」的兜底，三处全都只看沙箱账本。
    于是模型用 MCP 把活真干完了，引擎眼里它「什么都没做」：
    实测在桌面建出了目录，最后报 `coding-not-done`。

    判据是**双重的**，缺一不可：
      1. 工具名确实像写文件（`_MCP_WRITE_HINT`）；
      2. 路径真的在磁盘上存在。
    只看名字会被 `list_dir` 之类骗；只看路径会把 `read_file` 算成写。
    """
    name = str(getattr(call, "tool", "") or "").rsplit("__", 1)[-1]
    if not _MCP_WRITE_HINT.search(name):
        return []
    args = getattr(call, "args", None) or {}
    cands: list[str] = []
    for key in ("path", "file_path", "dir_path", "directory", "target"):
        v = args.get(key)
        if isinstance(v, str) and v.strip():
            cands.append(v.strip())
    out: list[str] = []
    for raw in cands:
        try:
            p = Path(raw).expanduser()
            if not p.is_absolute():
                continue
            if p.exists() and str(p) not in out:
                out.append(str(p))
        except (OSError, ValueError):
            continue
    return out


#: 工具名 -> 给人看的中文说法。
#: 为什么要有这张表：`edit`、`patch`、`exec.run` 这种英文内部名
#: 对用户没有信息量 —— 用户要的是「你在干什么」，不是「你调了哪个函数」。
_TOOL_LABEL = {
    "edit": "编辑",
    "patch": "批量修改",
    "write": "新建",
    "create": "新建",
    "delete": "删除",
    "move": "移动",
    "read": "读取",
    "glob": "查找文件",
    "grep": "搜索",
    "list": "列目录",
    "exec": "运行",
    "run": "运行",
    "read_file": "读取",
    "search": "搜索",
    "history": "查看版本记录",
    "diff": "查看改动",
    "restore": "回滚",
}


def _tool_label(tool: str) -> str:
    """把内部工具名翻成人话，认不出来就原样返回。

    **不要在这里编词**：认不出来的工具名原样显示，
    比猜一个错的说法强 —— 用户会按猜的那个去理解。
    """
    t = (tool or "").strip()
    if t in _TOOL_LABEL:
        return _TOOL_LABEL[t]
    # exec.run / fs.read 这类带命名空间的：取最后一段
    tail = t.split(".")[-1]
    if tail in _TOOL_LABEL:
        return _TOOL_LABEL[tail]
    return t


def _describe_call(call, result, box) -> str:
    """把一次工具调用说成人话，带上**改了哪个文件、多少行**。

    用户原话（2026-10-13，提了三次）：
      「我要的是什么样的思考过程：能在思考过程中看到改了哪些文件、
        改了多少行。」

    对照的样例（WorkBuddy 的输出）：
        编辑 依赖.txt +6 -0
        创建 13-数据包.md +188 -0

    原来这里只有 `edit → ok`。光有工具名和成败，
    **用户没法判断这个 Agent 是不是在乱改** ——
    「edit → ok」可能改了 2 行，也可能把整个项目重写了。

    行数怎么来的：`ToolBox.change_stats()` 用 difflib 逐行比对
    「改之前」和「改之后」。不用总行数差 —— 新建一个 300 行的文件
    是 +300 -0 而不是「总行数 +300」；
    改两处可能总行数 +0 而实际是 +2 -2。
    """
    tool = (call.tool or "") if hasattr(call, "tool") else str(call)
    label = _tool_label(tool)
    ok = bool(getattr(result, "ok", True))

    # 只显示文件名，不显示全路径 —— 全路径太长，关键信息被淹没
    path = ""
    args = getattr(call, "args", None) or {}
    if isinstance(args, dict):
        for k in ("path", "file", "target", "rel"):
            if args.get(k):
                path = str(args[k]).replace("\\", "/")
                break
    if not path:
        path = _brief(call) if isinstance(call, dict) else ""

    # 取文件名部分
    if "/" in path:
        path = path.rsplit("/", 1)[-1]

    # 有没有行数：**只有真的改了文件才有意义**
    # >> 这里原来对所有工具都加行数，搜索也显示「+7 -7」<<
    # grep/read/glob 根本没动文件，显示行数是**误导**：
    # 用户会以为「搜索顺带改了 7 行」。
    # 规矩：只有 write 类动作才报行数。
    stats = ""
    MUTATING = {"edit", "patch", "write", "create", "delete", "move"}
    mutating = (tool or "").split(".")[-1] in MUTATING
    if mutating and box is not None and hasattr(box, "all_change_stats"):
        try:
            all_stats = box.all_change_stats()
        except Exception:  # noqa: BLE001
            all_stats = []
        # 只取本次涉及的那个文件（同一文件改多次取累计）
        for rel, add, dele in all_stats:
            if path and rel.replace("\\", "/").endswith(path):
                stats = f" +{add} -{dele}"
                break
        else:
            if len(all_stats) == 1:
                _, add, dele = all_stats[0]
                stats = f" +{add} -{dele}"
            elif len(all_stats) > 1:
                total_a = sum(a for _, a, _ in all_stats)
                total_d = sum(d for _, d, _ in all_stats)
                stats = f"（{len(all_stats)} 个文件，+{total_a} -{total_d}）"

    tail = f" {path}{stats}" if path else stats
    mark = "" if ok else " 失败"
    if not tail.strip():
        return f"{label}{mark}" if mark else label
    return f"{label} {tail.strip()}{mark}"


def _quote_arg(value: str) -> str:
    import os
    import shlex
    if os.name != "nt":
        return shlex.quote(value)
    if any(c in value for c in '\"%!?\r\n'):
        raise ValueError("参数包含不能安全传给 Windows shell 的字符")
    return '"' + value + '"'


#: 命令开头这些写法都当作「用当前解释器」
_PY_HEADS = ("python ", "python3 ", "py ", "python.exe ", "python3.exe ")


def _pythonize(command: str, exe: str) -> str:
    """把命令开头的 `python` 换成当前解释器的绝对路径。

    为什么必须换：PATH 里的 `python` 常常不是项目用的那个。
    有 venv 的项目用系统 Python 去跑 pytest，会报
    「No module named pytest」，然后模型以为自己代码写错了，
    开始瞎改 —— 一个环境问题被误诊成代码问题。

    **但替换必须留痕。** 这是在悄悄改用户（或模型）写的命令：
    模型看到的是自己写的 ``python``，实际跑的是 venv 解释器。
    报错信息里的路径、traceback 行号都可能对不上，
    而模型不会知道这件事 —— **它会对着一个错误的报错位置修代码**。

    所以：真换了就把两行都记进日志。跑命令前也把实际执行的命令
    回显给模型（见 ``_log_pythonswap``）。
    """
    cmd = (command or "").strip()
    low = cmd.lower()
    for head in _PY_HEADS:
        if low.startswith(head):
            rest = cmd[len(head):]
            # 路径里有空格要加引号，否则 shell 会拆成两个参数
            new = f'"{exe}" {rest}' if " " in exe else f"{exe} {rest}"
            _log_pythonswap(cmd, new, exe)
            return new
    if low in ("python", "python3", "py"):
        new = f'"{exe}"' if " " in exe else exe
        _log_pythonswap(cmd, new, exe)
        return new
    return command


#: 换解释器的次数。用来发现「这一轮命令全被改了」这种异常情况。
_pythonswap_count = 0


def _log_pythonswap(before: str, after: str, exe: str) -> None:
    """记一笔解释器替换。**不留痕就是在骗模型** —— 报错位置会对不上。"""
    global _pythonswap_count
    _pythonswap_count += 1
    log.info("解释器已替换（模型写的是 %r，实际跑 %r）", before[:80], after[:120])
    log.debug("替换用的解释器：%s", exe)


def pythonswap_count() -> int:
    """本进程累计替换次数 —— 测试和诊断用。"""
    return _pythonswap_count


__all__ = ["EFFORT", "CodingEngine", "CodingResult"]
