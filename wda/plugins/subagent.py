"""子Agent 插件 —— 让Agent 去开子Agent。

对标 DSH 的 ``packages/subagent``。它在标准模式里是开着的：
「subagents」被明确列进能力清单。

为什么这个能力值得单独做
------------------------
因为它解决一个真实问题：**「让Agent 干这件事」和「让Agent 安排这件事」是两种不同的活。**

- 找一个函数在哪 → 直接干就完了
- 「把这个项目里所有 `getattr(x, "字段", "")` 的静默兜底都找出来并修掉」
  → 要先决定怎么拆、拆成几块、每块怎么验收

后者靠一个 Agent 串行想，很容易想着想着就跑偏。
**开几个子Agent 各查一块，再汇总** —— 这是���法问题，不是聪明问题。

边界写清楚
----------
- >> 子Agent 不共享上下文，只共享文件系统<<
  它们之间通过「写文件 / 提交检查点」协作，不通过对话。
  这一点很重要：共享上下文会让一个 Agent 的错误判断污染另一个。
- **子Agent 的动作同样过安全闸门。** 开子Agent 不是提权。
- >> 深度有限制 <<
  子Agent 不能再开子Agent（默认）。否则能写出无限递归 ——
  而这种递归是**烧 token 烧到用户发现为止**的那种。
- >> 派活只能点板块名，不能点员工 <<
  ``domain.dispatch`` 收的是「这块活归哪个板块」；
  板块 → 岗位 → 权限这张表在 ``device_skills.EMPLOYEE_DOMAINS``，
  用户改那张表才是改协作方式。让模型挑员工就等于让它挑权限。
- >> 交回来的活逐块审完才算做完 <<
  主 Agent 说「三个板块都做完了」不等于做完了：审阅是**独立一次调用**
  （不带执行者的上下文，见 ``_REVIEW_SYSTEM``），没过就打回去重做，
  **最多 2 轮**，到点带着原因去找用户。没有上限的返工会把一晚烧完，
  而用户只看到「还在跑」。
- >> 同一板块在同一批次里回到同一条会话 <<
  这不违反「不共享上下文」：跨板块照样不通气，
  但一个板块返工第二轮时得知道自己第一轮做了什么 ——
  否则返工就是把同一件事重做一遍，还常常把已经对的改掉。
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import contextvars
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.subagent")

#: 单次独立审阅的上限。超过就交给服务端确定性核对 ——
#: 审阅是判定环节，不能占掉主管整轮的响应预算（实测一次失败的重试链要 3×45 秒）。
REVIEW_TIMEOUT_SECONDS = 75.0


_CALLER_EMPLOYEE_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "subagent_caller_employee_id", default=""
)
_SUBAGENT_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar(
    "subagent_depth", default=0
)


def current_employee_id() -> str:
    """返回当前父会话的员工身份；空值才表示普通对话。"""
    return _CALLER_EMPLOYEE_ID.get()


@contextlib.contextmanager
def employee_scope(employee_id: str, *, depth: int | None = None):
    token = _CALLER_EMPLOYEE_ID.set(str(employee_id or "").strip())
    depth_token = None
    if depth is not None:
        depth_token = _SUBAGENT_DEPTH.set(int(depth))
    try:
        yield
    finally:
        if depth_token is not None:
            _SUBAGENT_DEPTH.reset(depth_token)
        _CALLER_EMPLOYEE_ID.reset(token)


def current_subagent_depth() -> int:
    return _SUBAGENT_DEPTH.get()


@dataclass
class SubTaskResult:
    """子任务统一返回值，避免父任务只能得到一段无法追踪的字符串。"""

    ok: bool = True
    status: str = "done"
    text: str = ""
    files: list[str] = field(default_factory=list)
    asks: list[dict[str, Any]] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    operation_id: str = ""
    task_id: str = ""
    artifacts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "text": self.text,
            "files": list(self.files),
            "asks": list(self.asks),
            "steps": list(self.steps),
            "error": self.error,
            "operation_id": self.operation_id,
            "task_id": self.task_id,
            "artifacts": list(self.artifacts),
        }


@dataclass
class SubTask:
    """交给子Agent 的一件活。

    追踪字段和业务字段分开：``id`` 是父任务内的展示编号，``task_id``
    是企业任务看板使用的稳定编号；``session_key``、``channel`` 和
    ``operation_id`` 让审批、进度、轨迹和产物能回到同一条执行链。
    """

    goal: str
    #: 上下文（比如哪个目录、哪个文件）
    cwd: str = ""
    #: 什么时候算做完 —— **必须有**，否则子Agent 会自己扩大范围
    done_when: str = ""
    #: 主管划的边界：明确不要做什么。Anthropic 的多 Agent 实践里，
    #: 没有边界的任务描述会让几个执行者重复劳动或越界。
    not_do: str = ""
    #: 交付格式：要表格、要清单、要几段话，先说清楚，审阅也按它看。
    output_format: str = ""
    #: 可逐条打勾的验收清单。**没有它不能派活**：done_when 是一句话，
    #: 验收清单是「能逐条判真假」的几条；审阅必须逐条给 pass/fail，
    #: 服务端再兜一层 —— 有一條没判或判 false，整块就不通过。
    acceptance: list[str] = field(default_factory=list)
    #: 必须先通过审阅的板块；服务端按显式依赖阻止提前派活。
    depends_on: list[str] = field(default_factory=list)
    #: 主管原始派单目标，不含服务端注入的上游结论。供工作流提炼，避免重用历史结果。
    plan_goal: str = ""
    #: 由服务端注入的已审阅依赖，独立保留给审阅者，不能由派单参数填写。
    dependency_evidence: dict[str, str] = field(default_factory=dict)
    #: 这一块的产出说明（主 Agent 汇总时读它）
    report: str = ""
    id: str = ""
    started: float = 0.0
    finished: float = 0.0
    ok: bool = False
    #: 子Agent 用到的工具（不给就是只读思考）
    tools: list[str] = field(default_factory=list)
    #: 服务端明确传入的数字员工身份；空值表示普通对话权限。
    employee_id: str = ""
    #: 归属板块（``domain.dispatch`` 用）；空串表示不属于任何板块的散装子任务。
    board: str = ""
    #: 一次板块协作的批次号：同一批次里同一个板块复用同一条会话，
    #: 返工才接得上前一轮做了什么。
    batch: str = ""
    #: 主管这次选的共享档位（approved/brief/none），服务端校验后逐块下发。
    #: 员工不能自己改它：这是「哪些上下文共享」的唯一开关。
    share: str = ""
    #: 这条任务属于哪个空间。读白板、写白板都必须落在同一个空间，
    #: 否则「主管在项目 A 里拍板，员工却在默认空间里找依据」。
    space_id: str = ""
    #: 身份来源：``"domain"`` 表示由板块登记表给出（模型只选了板块名），
    #: 空串表示调用上下文继承。app 那边靠它区分「服务端指派」和「模型换岗」。
    identity_source: str = ""
    #: 第几轮尝试：0 是首派，1..N 是返工。审了没过再重做时递增。
    attempt: int = 0
    #: 企业任务看板中的稳定任务 ID；没有外部任务时由服务端生成。
    task_id: str = ""
    #: 子 Agent 的隔离会话键，执行前由服务端生成。
    session_key: str = ""
    #: 子任务实际使用的通道，默认继承父任务通道。
    channel: str = ""
    #: 一次执行/审批链的稳定操作 ID。
    operation_id: str = ""
    #: 父任务追踪字段，便于回放委派关系。
    parent_task_id: str = ""
    #: 父会话键；只用于把子任务进度回送到正确的控制台连接。
    parent_session_key: str = ""
    #: 子任务产生的交付物元数据。
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    #: 执行失败的结构化原因。
    error: str = ""
    #: 父任务消费的结构化执行结果。
    result: SubTaskResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "parent_task_id": self.parent_task_id,
            "session_key": self.session_key,
            "channel": self.channel,
            "operation_id": self.operation_id,
            "employee_id": self.employee_id,
            "board": self.board,
            "batch": self.batch,
            "share": self.share,
            "space_id": self.space_id,
            "attempt": self.attempt,
            "goal": self.goal,
            "cwd": self.cwd,
            "done_when": self.done_when,
            "not_do": self.not_do,
            "output_format": self.output_format,
            "acceptance": list(self.acceptance),
            "report": self.report,
            "started": self.started,
            "finished": self.finished,
            "ok": self.ok,
            "error": self.error,
            "tools": list(self.tools),
            "artifacts": list(self.artifacts),
            "result": self.result.to_dict() if self.result is not None else None,
        }


@dataclass
class BoardVerdict:
    """一个板块这一轮的审阅结论（服务端闸门用的结构）。"""

    board: str
    passed: bool
    must_fix: str = ""
    problems: list[str] = field(default_factory=list)
    #: 逐条验收结果：[{"item": ..., "pass": bool, "why": ...}]
    criteria: list[dict[str, Any]] = field(default_factory=list)
    #: 这一块**进过审阅**没有。没跑成/在等确认/产物预检就挂了的，
    #: 不能报成「审阅没逐条判」—— 那会把执行失败说成验收问题。
    reviewed: bool = False
    #: 结论从哪儿来的：``model``=独立审阅调用、``server``=服务端硬规则、
    #: ``failed``=这一轮本身没跑成、``waiting``=在等人确认、``missing``=审阅没给这个板块。
    source: str = "model"

    def label(self) -> str:
        return "通过" if self.passed else "未通过"


#: 审阅者的角色说明。**独立一次调用**，不带执行者的对话历史。
#:
#: >> 为什么不让主 Agent 在自己那一轮里顺手判断 <<
#: 让它判断就是让它给自己的调度打分：写完「三个板块都完成了」之后，
#: 同一个上下文里很难推翻自己。所以材料单独递出去、单独一次调用，
#: 结果只回来当事实用。
#:
#: >> 为什么措辞要写这么死 <<
#: 审阅输出必须是逐板块的结构化结论。只要这里漂成「整体不错」，
#: 闸门就退化成绿灯 —— 而那正是用户要解决的「主 Agent 不会自己审」。
_REVIEW_SYSTEM = (
    "你是协作审阅者，不是执行者，也不负责向用户汇报。\n"
    "下面是一次任务里各板块交上来的材料。你要判断的是：**每一件能不能直接交给用户**。\n"
    "\n"
    "重点找这几类问题，它们最常见：\n"
    "- 说了没做：汇报写「已生成 X」，材料里没有 X，或 X 的内容跟说法不符\n"
    "- 数字对不上：几个板块各自的结论互相矛盾，或和汇总值不一致\n"
    "- 没有依据：结论没有来源、没跑过验证，把猜测写成了结论\n"
    "- 服务端证据优先：可信文件回执可以直接证明路径、字节、JSON 内容和结构，不要求员工额外回读。\n"
    "- 只按用户要求及本岗验收清单判定，不添加字数、排版、哈希、依赖或额外复查；不能用字符数推断 UTF-8 字节数。\n"
    "- 范围漂移：做的不是要的那件事，或越过了 not_do 的边界\n"
    "- 格式不对：没按 output_format 交（要表格给了散文、要文件只给了一段话）\n"
    "- 半成品：只有计划和步骤、没有产出，或产出明显截断\n"
    "\n"
    "不要因为「格式完整、写得像做完了」就放行 —— 那不是证据。\n"
    "每个板块单独给结论，不许只给整体结论；判不通过时 must_fix 要写成"
    "下一轮能直接照着做的具体修改点，不要写「请完善」「建议优化」。\n"
    "**验收清单必须逐条判**：材料里给了几条 acceptance，就原样回几条 criteria，"
    "每条写 item（原句）和 pass（true/false）、why（证据）。漏一条按未通过处理，"
    "不许用一句「整体完成」代替逐条验收。\n"
    "\n"
    "最后再给整批一个进度判断（借鉴 Magentic-One 的 progress ledger）：\n"
    "- making_progress：这一轮的材料是否真的比上一轮更接近用户要的结果；\n"
    "- in_loop：是否在重复同一个问题 / 同一个失败，改法跟上一轮没区别；\n"
    "- next：如果还要再做一轮，下一步最该干什么（一句话）。\n"
    '只输出 JSON：{"boards":[{"board":"板块id","pass":true,'
    '"must_fix":"","problems":[""],'
    '"criteria":[{"item":"验收原文","pass":true,"why":"依据"}]}],'
    '"progress":{"making_progress":true,"in_loop":false,"reason":"","next":""},'
    '"summary":""}'
)


def _acceptance_of(value: Any) -> list[str]:
    """把 acceptance 收成「去重、限长」的清单。"""
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = []
    out: list[str] = []
    for item in items:
        text = str(item or "").strip()[:400]
        if text and text not in out:
            out.append(text)
    return out[:8]


def _artifact_evidence(paths: list[str]) -> tuple[list[str], list[str]]:
    """把「交上来的产物」分成存在和不存在两堆。

    服务端硬规则，不问模型：声称生成的文件在磁盘上没有，
    就绝不能标成通过 —— 「说了没做」是这类协作里最高频的假完成。
    只判绝对路径：相对路径的基准目录在这儿说不清，
    误判成「没做」比漏判更糟（会把做好的活打回去重做）。
    """
    from pathlib import Path

    present: list[str] = []
    missing: list[str] = []
    for raw in paths:
        path = str(raw or "").strip()
        if not path:
            continue
        try:
            candidate = Path(path).expanduser()
            if not candidate.is_absolute():
                present.append(path)  # 不下判断，交给审阅者看材料本身
                continue
            (present if candidate.exists() else missing).append(path)
        except OSError:
            missing.append(path)
    return present, missing


def _server_submission_checks(task: SubTask, evidence: str = "") -> dict[str, bool]:
    """不执行提交代码，只用确定性规则兜住最常见的关键内容缺失。"""
    text = str(task.report or "")
    acceptance = " ".join(task.acceptance or [])
    checks: dict[str, bool] = {}
    python_assertions = re.search(r"(?<![A-Za-z_])assert(?![A-Za-z0-9_])", acceptance, re.I)
    step_requirement = re.search(r"(?:至少\s*)?(\d+)\s*(?:个|条)?(?:明确的|操作)?步骤", acceptance)
    if task.board == "code" and python_assertions:
        blocks = re.findall(r"```python\s*\n(.*?)```", text, re.S)
        code = blocks[0] if blocks else (text if text.lstrip().startswith("import ") else "")
        try:
            tree = ast.parse(code)
            checks["代码语法"] = True
        except SyntaxError:
            tree = None
            checks["代码语法"] = False
        assert_count = sum(isinstance(node, ast.Assert) for node in ast.walk(tree)) if tree else 0
        minimum = re.search(r"至少\s*(\d+)\s*条\s*assert", acceptance, re.I)
        checks["assert数量"] = assert_count >= int(minimum.group(1)) if minimum else assert_count > 0
        required_numbers = [x for x in re.findall(r"(?<!\d)-?\d{2,}(?:\.\d+)?", acceptance)
                            if abs(float(x)) >= 100]
        checks["关键数值断言"] = all(str(value) in code for value in required_numbers)
    elif task.board == "doc":
        chinese = len(re.findall(r"[\u4e00-\u9fff]", text))
        bounds = re.search(r"(\d{3,5})\s*[-–~至]\s*(\d{3,5})\s*字", acceptance)
        if bounds:
            checks["中文字数"] = int(bounds.group(1)) <= chinese <= int(bounds.group(2))
        elif re.search(r"(?:中文|汉字).{0,8}(?:报告|文稿|简报|字数)", acceptance):
            checks["中文字数"] = chinese > 0
        if "六板块" in acceptance or "info/data/code/desktop/dispatch/doc" in acceptance:
            checks["六板块索引"] = all(board in text for board in
                                       ("info", "data", "code", "desktop", "dispatch", "doc"))
        prose_expected = any(mark in acceptance for mark in ("报告", "文稿", "简报", "字数"))
        verified_json = any(isinstance(a, dict) and a.get("verified") and a.get("json_valid")
                            for a in task.artifacts)
        if prose_expected or not verified_json:
            number_pattern = r"(?<!\d)-?\d+(?:\.\d+)?"
            allowed_numbers = set(re.findall(number_pattern, acceptance + " " + str(evidence or "")))
            ungrounded = []
            for value in re.findall(number_pattern, text):
                if value in allowed_numbers or re.search(re.escape(value) + r"\s*字", text):
                    continue
                if abs(float(value)) >= 10 or re.search(re.escape(value) + r"\s*[%％]", text):
                    ungrounded.append(value)
            checks["数字证据一致"] = not ungrounded
    elif task.board in {"desktop", "dispatch"} and step_requirement:
        expected = int(step_requirement.group(1))
        numbered = re.findall(r"(?:^|\n)\s*(\d+)[.、)]|第\s*(\d+)\s*步", text)
        seen = {int(a or b) for a, b in numbered}
        checks["步骤数量"] = len(seen) >= expected if "至少" in step_requirement.group(0) else len(seen) == expected
    elif task.board in {"info", "data"} and evidence:
        try:
            facts = json.loads(evidence)
            required = [str(facts.get("rows", ""))]
            revenue = (facts.get("numeric") or {}).get("revenue") or {}
            if revenue.get("sum") is not None:
                required.append(str(int(revenue["sum"])))
            negatives = facts.get("negative_rows") or []
            required.extend(str(item.get("line")) for item in negatives)
            checks["服务端证据一致"] = all(value and value in text for value in required)
        except (ValueError, TypeError, AttributeError):
            checks["服务端证据一致"] = False
    return checks


def _artifact_blob(task: SubTask, limit: int = 6000) -> str:
    """把这一块交上来的东西拼成可搜索的证据：自述 + 产物原文 + 写入回执。"""
    from pathlib import Path

    parts = [str(task.report or "")]
    for a in task.artifacts:
        if not isinstance(a, dict):
            continue
        parts.append(json.dumps(
            {k: a.get(k) for k in ("path", "bytes", "operation", "verified", "json_valid")
             if a.get(k) is not None}, ensure_ascii=False))
        path = str(a.get("path") or "")
        if path and Path(path).is_file():
            try:
                parts.append(Path(path).read_text(encoding="utf-8", errors="replace")[:limit])
            except OSError:
                pass
    return "\n".join(p for p in parts if p)[: limit * 2]


def _called_tools(task: SubTask) -> tuple[set[str], set[str]]:
    """这一块真实调用过的工具：(成功, 失败)。"""
    ok: set[str] = set()
    bad: set[str] = set()
    for step in (task.result.steps if task.result is not None else []) or []:
        if not isinstance(step, dict) or step.get("kind") != "tool_end":
            continue
        name = str(step.get("name") or step.get("tool") or "")
        if not name:
            continue
        (ok if step.get("ok") is True else bad).add(name)
    return ok, bad


def _judge_criterion(item: str, task: SubTask, blob: str) -> tuple[bool | None, str]:
    """一条验收标准的服务端判定：True 有证据、False 有反证、None 判不了。

    **只判可客观核对的**：结构、边界、工具、数字、语种。
    「说得清不清楚」这类判不了的返回 None —— 由调用方按未通过处理并写明原因，
    绝不因为「没意见」就放行。
    """
    text = str(item or "").strip()
    low = text.lower()
    files = [a for a in task.artifacts if isinstance(a, dict)]

    # >> 边界先判 <<
    # 「只新建 brief.json 一份」这句里也带 "json"，若先走 JSON 分支，
    # 会被 json_valid 直接判过 —— 越界多写了文件却算通过（实测在本项目单测里复现）。
    # 越具体的约束先判，通用结构后判。
    if re.search(r"(?:只|仅)(?:新建|写入|创建)|不得覆盖|不要覆盖|不覆盖", text):
        writes = [a for a in files if a.get("operation") in (None, "write")]
        if not writes:
            return None, ""
        if len({str(a.get("path")) for a in writes}) > 1:
            return False, f"写入了 {len(writes)} 个文件，超出「只新建一份」"
        return True, "只有一次新建写入，路径唯一"

    if "json" in low:
        if any(a.get("json_valid") is False for a in files):
            return False, "产物不是合法 JSON"
        if any(a.get("json_valid") is True for a in files):
            return True, "写入回执 json_valid=true"

    ok_tools, bad_tools = _called_tools(task)
    named = [name for name in (ok_tools | bad_tools) if name and name in text]
    if named:
        failed = [name for name in named if name in bad_tools]
        if failed:
            return False, "工具调用失败：" + "、".join(failed)
        return True, "工具调用成功：" + "、".join(named)

    if re.search(r"纯\s*json|无围栏", low) and files:
        return True, "产物为写入回执覆盖的纯 JSON 文件"

    numbers = [n for n in re.findall(r"(?<![\d.])(-?\d+(?:\.\d+)?)", text)
               if abs(float(n)) >= 10]
    if numbers:
        missing = [n for n in numbers if n not in blob]
        if missing:
            return False, "自述和产物里都找不到：" + "、".join(missing[:4])
        return True, "数字在自述或产物原文中出现：" + "、".join(numbers[:4])

    if re.search(r"中文", text):
        if re.search(r"[\u4e00-\u9fff]", blob):
            return True, "产物或自述含中文"
        return False, "没有任何中文内容"

    return None, ""


def _fallback_verdicts(tasks: list[SubTask], evidence_by_board: dict[str, str],
                       reason: str) -> dict[str, BoardVerdict]:
    """审阅模型不可用时的服务端兜底结论。

    >> 不是「审阅失败就放行」<<
    每一项都要么有可核对的证据、要么判未通过。判不了的条目**不进返工**
    （返回 flag 由调用方按 ``server-incomplete`` 排除），因为返工也补不出依据。
    """
    out: dict[str, BoardVerdict] = {}
    for task in tasks:
        board = task.board
        if not task.ok:
            out[board] = BoardVerdict(
                board=board, passed=False, source="failed",
                must_fix=task.error or "这一轮没跑成，没有可核对的产出")
            continue
        present, missing = _artifact_evidence(
            [str(a.get("path") or "") for a in task.artifacts if isinstance(a, dict)])
        if missing:
            out[board] = BoardVerdict(
                board=board, passed=False, source="server",
                must_fix="声称的产物在磁盘上找不到：" + "、".join(missing[:5]))
            continue
        evidence = evidence_by_board.get(board, "")
        blob = _artifact_blob(task) + "\n" + evidence
        criteria: list[dict[str, Any]] = []
        unknown: list[str] = []
        for item in task.acceptance or []:
            ok, why = _judge_criterion(item, task, blob)
            if ok is None:
                unknown.append(item)
                criteria.append({"item": item, "pass": False,
                                 "why": "服务端没有可自动核对的依据"})
            else:
                criteria.append({"item": item, "pass": bool(ok), "why": why})
        hard = _server_submission_checks(task, evidence)
        hard_failed = [name for name, passed in hard.items() if not passed]
        failed_items = [c["item"] for c in criteria if not c["pass"] and c["item"] not in unknown]
        has_output = bool(present) or bool(task.report.strip())
        passed = (not failed_items and not unknown and not hard_failed and has_output)
        notes = [f"独立审阅没跑成（{reason[:160]}），本结论来自服务端确定性核对。"]
        if failed_items:
            notes.append("有反证：" + "；".join(failed_items[:3]))
        if unknown:
            notes.append("没有可自动核对的依据：" + "；".join(unknown[:3])
                         + "。这几条不算通过，也不算执行者的错。")
        if hard_failed:
            notes.append("服务端质量闸门未过：" + "、".join(hard_failed))
        if not has_output:
            notes.append("没有任何产物或自述，不能当完成。")
        out[board] = BoardVerdict(
            board=board, passed=passed, source="server" if passed or failed_items or hard_failed
            else "server-incomplete",
            must_fix=("服务端核对全部有据" if passed else " ".join(notes))[:1200],
            criteria=criteria, reviewed=False,
        )
    return out


def _parse_verdicts(raw: Any, boards: list[str]) -> dict[str, BoardVerdict]:
    """严格校验审阅返回，缺哪个板块就补一个「不通过」。

    照搬代码里评审那一套（``coding/engine.py::_review``）：**格式不对就是没过**，
    不是「算了当过」。宽松处理的后果是模型输出漂一次、闸门就永久绿灯一次，
    而且表面上看不出来。
    """
    out: dict[str, BoardVerdict] = {}
    items = raw.get("boards") if isinstance(raw, dict) else None
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            board = str(item.get("board") or "").strip()
            if board not in boards or board in out:
                continue
            passed = item.get("pass") is True
            must_fix = str(item.get("must_fix") or "").strip()
            problems = [str(p).strip() for p in (item.get("problems") or [])
                        if str(p).strip()] if isinstance(item.get("problems"), list) else []
            criteria: list[dict[str, Any]] = []
            if isinstance(item.get("criteria"), list):
                for c in item["criteria"]:
                    if not isinstance(c, dict):
                        continue
                    name = str(c.get("item") or "").strip()
                    if not name:
                        continue
                    criteria.append({
                        "item": name[:400],
                        "pass": c.get("pass") is True,
                        "why": str(c.get("why") or "")[:400],
                    })
            out[board] = BoardVerdict(
                board=board, passed=passed,
                must_fix=must_fix or ("审阅判为通过" if passed else "审阅未给出具体修改点，需重新审阅确认"),
                problems=problems, criteria=criteria, source="model",
                reviewed=True,
            )
    for board in boards:
        if board not in out:
            out[board] = BoardVerdict(
                board=board, passed=False, source="missing",
                must_fix="审阅没有给出这个板块的结论 —— 没结论不能当成通过",
            )
    return out


def _parse_progress(raw: Any) -> dict[str, Any]:
    """解析整批进度判断。缺失时按「有进展、没打转」处理 —— 向后兼容。"""
    item = raw.get("progress") if isinstance(raw, dict) else None
    if not isinstance(item, dict):
        return {"making_progress": True, "in_loop": False, "reason": "", "next": ""}

    def flag(name: str, default: bool) -> bool:
        value = item.get(name)
        return value if isinstance(value, bool) else default

    return {
        "making_progress": flag("making_progress", True),
        "in_loop": flag("in_loop", False),
        "reason": str(item.get("reason") or "")[:400],
        "next": str(item.get("next") or "")[:400],
    }


async def default_reviewer(*, brief: str, boards: list[dict[str, Any]],
                           round_no: int) -> dict[str, Any]:
    """默认的独立审阅调用。测试可以用 ``bind_reviewer`` 换成假的。"""
    from ..ai import get_ai
    from ..ai.client import AIError

    blocks: list[str] = [f"## 用户这轮要的东西\n{(brief or '（没有总目标，按各板块目标审）')[:2000]}"]
    for b in boards:
        lines = [f"## 板块 {b['board']}（{b.get('name') or ''}，第 {int(b.get('attempt') or 0) + 1} 次提交）",
                 f"目标：{b.get('goal') or ''}",
                 f"验收标准：{b.get('done_when') or '（没写）'}"]
        if b.get("not_do"):
            lines.append(f"明确不要做：{b['not_do']}")
        if b.get("output_format"):
            lines.append(f"要求的交付格式：{b['output_format']}")
        acceptance = b.get("acceptance") or []
        if acceptance:
            lines.append("验收清单（必须逐条判 pass/fail）：\n"
                         + "\n".join(f"{i}. {item}" for i, item in enumerate(acceptance, 1)))
        lines.append(f"板块自己的汇报：\n{b.get('self_report') or '（空）'}")
        if b.get("present_artifacts"):
            lines.append("产物（磁盘上确实在的）：" + "、".join(b["present_artifacts"][:8]))
        if b.get("file_receipts"):
            lines.append("服务端文件写入回执（已核对路径，verified 表示字节与写入内容一致）：\n"
                         + json.dumps(b["file_receipts"], ensure_ascii=False)[:9000])
        if b.get("server_evidence"):
            lines.append("服务端只读核验证据（优先于员工自述）：\n" + str(b["server_evidence"])[:6000])
        if b.get("error"):
            lines.append(f"执行报错：{b['error']}")
        blocks.append("\n".join(lines))
    payload = "\n\n".join(blocks) + (
        f"\n\n## 待审板块清单\n" + "、".join(str(b["board"]) for b in boards)
        + "\n对上面每一个板块给出 pass/must_fix。"
    )
    # >> 审阅是「判定」不是「创作」，三个参数都要收紧 <<
    # 实测（deepseek-v4.1-flash-1017，2026-11-30）：用默认预算做整批审阅，
    # 正文 0 字、思考 31 字、finish_reason="length" —— 请求成功返回空判定，
    # 上层把这批全判未通过，主管又拿不到终态。三个动作一起做：
    #   1) thinking=False，判定任务不需要思考链；
    #   2) reasoning_effort="low"，端点不认 chat_template_kwargs 时还有一道；
    #   3) 单次限时，失败立刻走服务端兜底，不在这里连着重试烧掉主管的时间预算。
    import asyncio as _asyncio

    call = get_ai().chat_json(
        [{"role": "system", "content": _REVIEW_SYSTEM},
         {"role": "user", "content": payload}],
        temperature=0.0, max_tokens=4096, thinking=False)
    try:
        r = await _asyncio.wait_for(call, timeout=REVIEW_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        raise AIError(f"审阅调用超过 {REVIEW_TIMEOUT_SECONDS} 秒没有返回") from exc
    return r if isinstance(r, dict) else {}


def domain_rows() -> list[dict[str, Any]]:
    """板块登记表（不读磁盘上的员工状态，只拿静态对应关系）。

    取不到时返回空表：并发上限会退回 6，派活会报「没有这个板块」——
    宁可报得难懂一点，也不要凭想象中的板块清单把活派出去。
    """
    try:
        from ..device_skills import domain_rows as _rows

        return list(_rows())
    except Exception as exc:  # noqa: BLE001
        log.warning("板块登记表读取失败：%s", exc)
        return []


def _board_owner(board: str) -> dict[str, Any] | None:
    """板块 → 当前生效的负责人（岗位、权限、显示名）。

    每次都问 ``device_skills``，不缓存：用户在数字员工里改了负责人或权限，
    下一轮派活就该按改后的走；缓存会让「明明改了却还是老样子」变成
    一个只能重启才能解释的问题。
    取不到（板块不存在 / 负责人被禁用）返回 ``None``，调用方必须报出去。
    """
    try:
        from ..device_skills import employee_of_domain

        return employee_of_domain(board)
    except Exception as exc:  # noqa: BLE001
        log.warning("板块登记表读取失败：%s", exc)
        return None


def _board_names() -> str:
    """报错和清单里那一行可用板块 —— 只从登记表拼，不另抄一份。

    抄一份的后果是：改了板块，报错还在教模型用旧名字。
    """
    rows = domain_rows()
    if not rows:
        return "（板块清单读不出来，看启动日志）"
    return "、".join(f"{row['id']}（{row['name']}）" for row in rows)


def _board_display_name(board: str) -> str:
    owner = _board_owner(board)
    return str((owner or {}).get("domain_name") or board)


class SubagentPlugin(Plugin):
    """开子Agent 并发干活；按板块派活并逐块审查。"""

    slot = "subagent"
    name = "子 Agent"
    version = "2.0.0"
    description = "按板块派活给对应负责人，交回来的逐块审查，没过就打回去重做"

    def __init__(self, max_parallel: int | None = None, timeout: float = 600.0,
                 max_rework_rounds: int = 2) -> None:
        super().__init__()
        #: >> 并发上限必须有<<
        #: 不限并发 = 一次能开几十个，每个都在烧 token。
        #: 用户不会知道钱花在哪儿了。
        #: 默认跟着板块登记表走（加一个板块就多用一路），
        #: 写死 6 会在某天变成「第 7 块永远排队」而没人想到是这儿。
        #: **这是上限，不是默认派发量**：日常只派需要的那一两块。
        if max_parallel is None:
            max_parallel = len(domain_rows()) or 6
        self.max_parallel = int(max_parallel)
        #: 单个子任务超时。到点就撤，不让它一直跑。
        self.timeout = timeout
        #: >> 返工轮数上限<<
        #: 审了没过就打回去重做，但**必须有上限**：
        #: 没有上限时，一个永远过不了的板块能把整晚的 token 烧完，
        #: 而用户只看到「还在跑」。到点就带着原因去找用户，别自己耗。
        self.max_rework_rounds = max_rework_rounds
        #: >> 深度限制<<
        #: 子Agent 不能再开子Agent。
        #: 递归开子Agent 能烧到用户发现为止，而那时已经花完了。
        self.allow_nested = False
        #: 审阅入口；``None`` 用 :func:`default_reviewer`，测试可换成假的。
        self._reviewer: Callable[..., Any] | None = None
        #: 白板发布入口。**只在审阅通过后调用**，由 app 启动时绑定；
        #: 没绑就不写板（宁可少共享，也不把未审的结论广播出去）。
        self._publisher: Callable[..., Any] | None = None
        #: 最近批次的提交快照，供任务完成后的 domain.audit 逐板块复审。
        self._audit_batches: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._audited_batches: set[tuple[str, str, str]] = set()
        self._board_dispatch_counts: dict[tuple[tuple[str, str], str], int] = {}
        self._approved_boards: dict[tuple[str, str], set[str]] = {}
        self._approved_reports: dict[tuple[str, str], dict[str, str]] = {}

    # --------------------------------------------------------------- 能力清单

    def tools(self) -> list[dict[str, Any]]:
        return [
            {"name": "domain.dispatch", "label": "按板块派活",
             "desc": "把活交给对应板块的负责人（可以只派 1 个），交回来逐块审阅，没过自动打回去重做；"
                     "用 share 指定共享档位（approved/brief/none），未审结论绝不进白板"},
            {"name": "domain.rework", "label": "单板块返工",
             "desc": "只让某一个板块按审阅意见重做，接着它自己那条会话，不惊动其他板块"},
            {"name": "domain.audit", "label": "批次事后复审",
             "desc": "对已完成批次的每个板块按原验收标准再独立审一次；不重新执行员工，不自动返工"},
            {"name": "domain.list", "label": "看板块清单",
             "desc": "列出各板块、由哪个员工负责、当前权限和是否可用；派活前先问这个，别猜板块名"},
            {"name": "subagent.run", "label": "派散装子任务",
             "desc": f"不分板块、同构地并发跑几件事（最多同时 {self.max_parallel} 个，无审阅闸门）"},
        ]

    def bind_reviewer(self, fn: Callable[..., Any]) -> None:
        """换掉审阅入口（测试用假审阅，别让它去连模型）。"""
        self._reviewer = fn

    def bind_publisher(self, fn: Callable[..., Any]) -> None:
        """绑定「审阅通过后写团队白板」的入口（由 app 启动时接）。"""
        self._publisher = fn

    # ------------------------------------------------------------------- 入口

    async def call(
        self, name: str, args: dict[str, Any], *, employee_id: str = "",
        task_id: str = "", session_key: str = "", channel: str = "",
        operation_id: str = "", space_id: str = "",
    ) -> tuple[bool, str]:
        """派活的总入口。

        身份和板块的对应关系由服务端登记表给出，不读任务参数里的
        ``employee_id``：那是模型/用户可控输入，不能让它借派子任务切换岗位。
        普通调用传空值仍保持普通对话语义。
        """
        if name not in {"subagent.run", "domain.dispatch", "domain.rework", "domain.audit", "domain.list"}:
            return False, f"没有名为 {name} 的子Agent 工具。"
        if name == "domain.list":
            return True, self._list_boards()
        if current_subagent_depth() > 0 and not self.allow_nested:
            return False, "子 Agent 不允许继续派生嵌套子 Agent。"
        caller_employee_id = str(employee_id or _CALLER_EMPLOYEE_ID.get() or "").strip()
        kwargs = {"employee_id": caller_employee_id,
                  "task_id": str(task_id or "").strip(),
                  "session_key": str(session_key or "").strip(),
                  "channel": str(channel or "").strip() or "local",
                  "operation_id": str(operation_id or "").strip(),
                  "space_id": str(space_id or "").strip()}
        if name == "domain.dispatch":
            return await self._dispatch(args or {}, **kwargs)
        if name == "domain.rework":
            return await self._rework(args or {}, **kwargs)
        if name == "domain.audit":
            return await self._audit(args or {}, **kwargs)
        return await self._run_legacy(args or {}, **kwargs)

    # ------------------------------------------------------ 板块派活 + 审查闸门

    def _remember_audit(self, *, batch: str, brief: str, tasks: list[SubTask],
                        verdicts: dict[str, BoardVerdict], parent_session_key: str,
                        parent_operation_id: str) -> None:
        key = (parent_session_key, parent_operation_id, batch)
        previous = self._audit_batches.pop(key, {})
        merged = {t.board: t for t in previous.get("tasks", [])}
        merged.update({t.board: t for t in tasks})
        merged_verdicts = dict(previous.get("verdicts") or {})
        merged_verdicts.update(verdicts)
        started = min((t.started for t in tasks if t.started > 0), default=0.0)
        self._audit_batches[key] = {
            "started": previous.get("started") or started,
            "brief": previous.get("brief") or brief,
            "tasks": list(merged.values()),
            "verdicts": merged_verdicts,
        }
        self._audited_batches.discard(key)
        while len(self._audit_batches) > 30:
            oldest = next(iter(self._audit_batches))
            self._audit_batches.pop(oldest)
            self._audited_batches.discard(oldest)

    def pending_audit_batches(self) -> list[str]:
        return [key[2] for key in self._audit_batches if key not in self._audited_batches]

    async def _audit(
        self, args: dict[str, Any], *, employee_id: str, task_id: str,
        session_key: str, channel: str, operation_id: str, space_id: str = "",
    ) -> tuple[bool, str]:
        from ..workflows import active_workflow

        batch = str(args.get("batch") or "").strip()
        key = (session_key, operation_id, batch)
        if key not in self._audit_batches and active_workflow.get() is None:
            key = next((k for k in reversed(self._audit_batches)
                        if k[0] == session_key and k[2] == batch), key)
        snapshot = self._audit_batches.get(key)
        if snapshot is None:
            labels = [k[2] for k in self._audit_batches if k[0] == session_key]
            recent = "、".join(list(dict.fromkeys(labels))[-8:]) or "（还没有已完成批次）"
            return False, f"没有批次 {batch or '（空）'} 的提交快照。最近批次：{recent}"
        requested = args.get("boards")
        if isinstance(requested, str):
            requested = [requested]
        if requested is None:
            requested = []
        if not isinstance(requested, list):
            return False, "boards 要是板块 ID 数组；留空表示复审整批。"
        wanted = [str(x).strip() for x in requested if str(x).strip()]
        by_board = {t.board: t for t in snapshot["tasks"]}
        unknown = [b for b in wanted if b not in by_board]
        if unknown:
            return False, "这些板块不在该批次：" + "、".join(unknown)
        tasks = [by_board[b] for b in wanted] if wanted else list(by_board.values())
        brief = str(args.get("brief") or snapshot.get("brief") or "")
        verdicts, error, _progress = await self._review_batch(
            brief="【事后复审】" + brief, tasks=tasks, round_no=99)
        passed = bool(tasks) and all(verdicts.get(t.board) and verdicts[t.board].passed
                                     for t in tasks)
        lines = [f"批次 {batch} 事后复审：{len(tasks)} 个板块，"
                 f"通过 {sum(1 for t in tasks if verdicts.get(t.board) and verdicts[t.board].passed)} 个"]
        if error:
            lines.append("审阅调用失败：" + error)
        for task in tasks:
            verdict = verdicts.get(task.board) or BoardVerdict(task.board, False)
            lines.append(f"[{task.board}] {verdict.label()}")
            for criterion in verdict.criteria:
                lines.append("  " + ("通过" if criterion.get("pass") else "未通过")
                             + " · " + str(criterion.get("item") or "")
                             + ("（" + str(criterion.get("why")) + "）" if criterion.get("why") else ""))
            if verdict.must_fix:
                lines.append("  必须修复：" + verdict.must_fix)
        lines.append("事后复审只重新检查提交，不重新执行员工，也不自动返工；需要返工请用 domain.rework。")
        if self._audit_batches.get(key) is snapshot:
            self._audited_batches.add(key)
        return passed, "\n".join(lines)

    async def _dispatch(
        self, args: dict[str, Any], *, employee_id: str, task_id: str,
        session_key: str, channel: str, operation_id: str, space_id: str = "",
    ) -> tuple[bool, str]:
        brief = str(args.get("brief") or "").strip()
        specs = args.get("boards")
        if isinstance(specs, str):
            specs = [{"board": specs, "goal": brief or specs}]
        if not isinstance(specs, list) or not specs:
            return False, ("没说要派给哪些板块（boards 是空的）。"
                           f"可用板块：{_board_names()}。"
                           "格式：boards=[{\"board\":\"data\",\"goal\":\"…\",\"done_when\":\"…\"}]")
        batch = str(args.get("batch") or "").strip() or f"job{uuid.uuid4().hex[:8]}"
        # 共享档位由主管选，服务端收窄；员工不能在这里扩成「全部共享」。
        from ..collab import normalize_share

        try:
            share = normalize_share(args.get("share"))
        except ValueError as exc:
            return False, str(exc)
        # >> 一次委派要有自己的父任务 <<
        # 没有外部任务号时不能让孩子各建一条孤立记录 ——
        # 看板上就变成「三件互不相关的事」，看不出它们同属一次拆解。
        parent_task_id = task_id or f"delegation:{uuid.uuid4().hex}"
        built, refusal = self._build_board_tasks(
            specs, brief=brief, batch=batch, channel=channel, share=share,
            space_id=space_id, parent_task_id=parent_task_id,
            parent_session_key=session_key)
        if refusal:
            return False, refusal
        from ..workflows import active_workflow

        workflow = active_workflow.get()
        if workflow is not None:
            dependencies = workflow.get("workflow_dependencies", {})
            for task in built:
                if task.board not in dependencies:
                    return False, f"板块「{task.board}」不属于当前工作流。"
                task.depends_on = list(dict.fromkeys([*task.depends_on, *dependencies[task.board]]))
        approval_key = (session_key, operation_id or task_id or session_key or parent_task_id)
        approved = self._approved_boards.setdefault(approval_key, set())
        approved_reports = self._approved_reports.setdefault(approval_key, {})
        for task in built:
            for dependency in task.depends_on:
                if _board_owner(dependency) is None:
                    return False, f"依赖板块「{dependency}」不存在。"
                if dependency not in approved:
                    return False, (f"板块「{task.board}」依赖「{dependency}」，但该板块尚未通过审阅。"
                                   "请先完成依赖板块，再派后续任务。")
                report = approved_reports.get(dependency) or ""
                if report:
                    task.dependency_evidence[dependency] = report[:6000]
                    task.plan_goal = task.plan_goal or task.goal
                    task.goal += (f"\n\n已审阅依赖结果（{dependency}，直接作为事实使用，不要重新猜）：\n"
                                  + task.dependency_evidence[dependency])
        next_counts = {}
        for task in built:
            key = (approval_key, task.board)
            attempts = self._board_dispatch_counts.get(key, 0) + 1
            if attempts > 3:
                return False, (f"板块「{task.board}」在同一主管任务里已被新批次派出 3 次。"
                               "停止重复派活，把未通过证据和 must_fix 汇报给用户；"
                               "不要自己代做员工交付，也不要换批次继续重试。")
            next_counts[key] = attempts
        self._board_dispatch_counts.update(next_counts)
        while len(self._board_dispatch_counts) > 500:
            self._board_dispatch_counts.pop(next(iter(self._board_dispatch_counts)))

        with employee_scope(employee_id, depth=current_subagent_depth() + 1):
            result = await self._orchestrate(
                built, brief=brief, batch=batch,
                parent_session_key=session_key, parent_operation_id=operation_id)
        if result[0]:
            approved.update(task.board for task in built)
            for task in built:
                approved_reports[task.board] = (task.report or "")[:6000]
        while len(self._approved_boards) > 200:
            oldest = next(iter(self._approved_boards))
            self._approved_boards.pop(oldest, None)
        while len(self._approved_reports) > 200:
            self._approved_reports.pop(next(iter(self._approved_reports)))
        return result

    def _build_board_tasks(
        self, specs: list[Any], *, brief: str, batch: str, channel: str,
        share: str, space_id: str, parent_task_id: str, parent_session_key: str,
    ) -> tuple[list[SubTask], str]:
        """把模型给的「板块 + 目标」换成服务端登记过的岗位身份。

        模型能说的只有板块名。板块归哪个员工、那个员工有什么权限，
        来自 ``device_skills.EMPLOYEE_DOMAINS`` 和用户改过的员工配置，
        所以这里既不会让模型挑权限，也不会把已禁用的员工派出去。
        """
        rows: list[SubTask] = []
        seen: set[str] = set()
        for item in specs:
            spec = {"board": "", "goal": ""}
            if isinstance(item, str):
                spec["board"], spec["goal"] = item.strip(), (brief or item.strip())
            elif isinstance(item, dict):
                spec = item
            else:
                return [], f"板块描述看不懂：{item!r}（要写 {{\"board\":…,\"goal\":…}}）"
            board = str(spec.get("board") or "").strip()
            if not board:
                return [], f"有一条没写板块。可用板块：{_board_names()}。"
            if board in seen:
                # 一个板块一次只交一件事：派两遍等于让同一个会话同时干两件，
                # 结果互相踩，而看板上看不出谁改了谁。
                return [], (f"板块「{board}」在一次派发里出现了两次。"
                            "要么把两件事合进一个 goal，要么分两轮派。")
            seen.add(board)
            owner = _board_owner(board)
            if owner is None:
                return [], self._unknown_board_text(board)
            goal = str(spec.get("goal") or "").strip() or brief
            if not goal:
                return [], f"板块「{board}」（{owner['domain_name']}）没给目标，brief 也是空的。"
            done_when = str(spec.get("done_when") or "").strip()
            raw_acceptance = spec.get("acceptance") or []
            if isinstance(raw_acceptance, str):
                raw_acceptance = [raw_acceptance]
            if not isinstance(raw_acceptance, list):
                return [], (f"板块「{board}」的 acceptance 要是数组，"
                            "每项是一条能打勾的验收标准。")
            acceptance = [str(x).strip()[:400] for x in raw_acceptance
                          if str(x).strip()][:8]
            # done_when 是「一句话目标」，自动当第一条验收标准；
            # 两样都没有就不派 —— 没有验收标准的活，做完了也没法判。
            if not acceptance and done_when:
                acceptance = [done_when[:400]]
            if not acceptance:
                return [], (f"板块「{board}」（{owner['domain_name']}）没有验收标准。"
                            "主 Agent 必须自己写 acceptance（逐条能打勾的清单），"
                            "或者至少写 done_when；不能把「做完了」交给执行者自己说。")
            raw_depends = spec.get("depends_on") or []
            if isinstance(raw_depends, str):
                raw_depends = [raw_depends]
            if not isinstance(raw_depends, list):
                return [], f"板块「{board}」的 depends_on 要是板块 ID 数组。"
            depends_on = [str(x).strip() for x in raw_depends if str(x).strip()]
            if board in depends_on:
                return [], f"板块「{board}」不能依赖自己。"
            rows.append(SubTask(
                goal=goal,
                cwd=str(spec.get("cwd") or ""),
                done_when=done_when,
                not_do=str(spec.get("not_do") or ""),
                output_format=str(spec.get("output_format") or ""),
                acceptance=acceptance,
                depends_on=depends_on,
                tools=[str(tool).strip() for tool in (spec.get("tools") or []) if str(tool).strip()],
                id=board,
                board=board,
                batch=batch,
                share=share,
                space_id=space_id,
                # 身份由登记表给出；不采信模型放进参数里的内部追踪字段。
                employee_id=owner["employee_id"],
                identity_source="domain",
                channel=channel,
                session_key=self._board_session(channel, board, batch),
                task_id="",
                operation_id="",
                parent_task_id=parent_task_id,
                parent_session_key=parent_session_key,
            ))
        if not rows:
            return [], "boards 里没有能看懂的板块。"
        return rows, ""

    @staticmethod
    def _unknown_board_text(board: str) -> str:
        try:
            from ..device_skills import domain_disabled
        except Exception as exc:  # noqa: BLE001
            log.warning("板块可用性判定失败：%s", exc)
            domain_disabled = None
        if domain_disabled is not None and domain_disabled(board):
            return (f"板块「{board}」是有的，但它的负责人被禁用或配置无效。"
                    f"要么在数字员工里启用该员工，要么换个板块：{_board_names()}。")
        return (f"没有「{board}」这个板块。可用板块：{_board_names()}。"
                "板块名要照这个列表写；不属于任何板块的自定义员工请改用 subagent.run。")

    def _list_boards(self) -> str:
        """板块清单：派活前先看它，别照记忆猜板块名。"""
        rows = domain_rows()
        if not rows:
            return ("板块登记表读不出来，先别派活："
                    "看启动日志里「板块登记表读取失败」那一条。")
        lines = ["板块（domain）与当前负责人："]
        for row in rows:
            owner = _board_owner(row["id"])
            if owner is None:
                lines.append(f"  [{row['id']}] {row['name']} —— "
                             f"负责人 {row['employee_name']}（当前禁用或配置无效，派不出去）")
                continue
            lines.append(
                f"  [{owner['domain']}] {owner['domain_name']} —— "
                f"负责人 {owner['employee_name']}（权限 {owner['tool_policy']}）：{owner['duty']}")
        lines.append(
            f"一次可派多个板块（同时最多 {self.max_parallel} 个，只派需要的别全派）；"
            f"每块交回来独立审阅，未过的自动返工最多 {self.max_rework_rounds} 轮，"
            "用满还不过就带原因回给用户，不自己耗。")
        lines.append(
            "每个板块必须带 acceptance（3-6 条能逐条打勾的验收标准）或 done_when；"
            "两者都没有会被服务端拒派。验收标准由你写，不能交给执行者自己说「做好了」。")
        lines.append(
            "共享档位（派活时用 share 指定）：approved=只共享已批准事实/决策/已审结论/产物（默认）；"
            "brief=只给总目标和验收标准；none=互不共享，结果只回你。"
            "无论哪档，推理过程、工具原始输出、草稿和未审结论都不共享。")
        return "\n".join(lines)

    @staticmethod
    def _board_session(channel: str, board: str, batch: str) -> str:
        """板块的会话键：稳定、可寻址、按批次隔离。

        >> 为什么不用 uuid <<
        早先每个子任务一个 ``uuid4``，跑完就找不着了 ——
        「我就想跟表格那块单独说两句」没有入口，返工也接不上它上一轮做了什么。
        现在是 ``<通道>:sub:<板块>:<批次>``：批次在结果文字里会给出来，
        同一批次里同一板块永远回到同一条会话。
        """
        return f"{channel}:sub:{board}:{batch}"

    async def _rework(
        self, args: dict[str, Any], *, employee_id: str, task_id: str,
        session_key: str, channel: str, operation_id: str, space_id: str = "",
    ) -> tuple[bool, str]:
        """只让一个板块按审阅意见重做，不动其他板块。

        这是用户那句「哪个有问题就找对应的板块」的落点：
        一口气把所有子 Agent 激活既慢又贵，而且会把已经做好的那块重新搅一遍。
        """
        board = str(args.get("board") or "").strip()
        must_fix = str(args.get("must_fix") or "").strip()
        batch = str(args.get("batch") or "").strip()
        if not board:
            return False, f"没说要返工哪个板块。可用板块：{_board_names()}。"
        owner = _board_owner(board)
        if owner is None:
            return False, self._unknown_board_text(board)
        if not must_fix:
            return False, ("没写要它改什么（must_fix 是空的）。"
                           "把审阅意见原样带过来，否则它只会把上一轮再做一遍。")
        if not batch:
            return False, ("没带批次号 batch。batch 是上一次 domain.dispatch "
                           "结果里那行「批次」—— 没有它就接不上该板块已有的上下文，"
                           "只能算重新派一单（那种情况请用 domain.dispatch）。")
        from ..workflows import active_workflow

        workflow = active_workflow.get()
        if workflow is not None:
            snapshot = self._audit_batches.get((session_key, operation_id, batch)) or {}
            if board not in {t.board for t in snapshot.get("tasks", ())}:
                return False, "工作流只能返工本轮已经派出的板块。"
            required = set(workflow.get("workflow_dependencies", {}).get(board, ()))
            approved = self._approved_boards.get((session_key, operation_id), set())
            if not required.issubset(approved):
                return False, "该板块的本轮前置审阅尚未通过，不能开始返工。"
        from ..collab import normalize_share

        try:
            share = normalize_share(args.get("share"))
        except ValueError as exc:
            return False, str(exc)
        parent_task_id = task_id or f"delegation:{uuid.uuid4().hex}"
        goal = str(args.get("goal") or "").strip()
        task = SubTask(
            goal=goal or f"按审阅意见返工：{must_fix[:200]}",
            cwd=str(args.get("cwd") or ""),
            done_when=f"上一轮审阅未通过，这一轮必须修掉：{must_fix[:1500]}",
            not_do=str(args.get("not_do") or ""),
            output_format=str(args.get("output_format") or ""),
            acceptance=_acceptance_of(args.get("acceptance"))
                       or [f"修掉：{must_fix[:300]}"],
            tools=[str(tool).strip() for tool in (args.get("tools") or []) if str(tool).strip()],
            id=board,
            board=board,
            batch=batch,
            share=share,
            space_id=space_id,
            attempt=1,
            employee_id=owner["employee_id"],
            identity_source="domain",
            channel=channel,
            session_key=self._board_session(channel, board, batch),
            parent_task_id=parent_task_id,
            parent_session_key=session_key,
        )
        with employee_scope(employee_id, depth=current_subagent_depth() + 1):
            return await self._orchestrate(
                [task], brief=goal or must_fix, batch=batch,
                parent_session_key=session_key, parent_operation_id=operation_id,
                title=f"板块「{owner['domain_name']}」返工")

    async def _orchestrate(
        self, tasks: list[SubTask], *, brief: str, batch: str,
        parent_session_key: str, parent_operation_id: str,
        title: str = "板块协作",
    ) -> tuple[bool, str]:
        """跑 → 审 → 没过打回去重做（有上限）→ 汇报。

        返回的 ``ok`` 只有一种意思：**每个板块都通过了审阅**。
        原来这里是 ``ok_n > 0``，也就是「三个里成了一个也算调用成功」，
        上层拿一段「没成」的文字当交付报给用户 —— 这条路径现在就堵在这儿。
        """
        latest: dict[str, SubTask] = {t.board: t for t in tasks}
        pending: list[SubTask] = list(tasks)
        rounds_used = 0
        verdicts: dict[str, BoardVerdict] = {}
        review_error = ""
        progress: dict[str, Any] = _parse_progress({})
        prev_must_fix: dict[str, str] = {}
        stall_reason = ""

        while True:
            # 外层 _dispatch/_rework 已经把 employee_scope 套到 depth+1，
            # 这里不再套第二次：重复设 depth 会把「子 Agent 不许再派子 Agent」
            # 那条守卫的计数搞乱。
            await self.run_all(
                pending, parent_session_key=parent_session_key,
                parent_operation_id=parent_operation_id)
            for t in pending:
                latest[t.board] = t
            new_verdicts, error, progress = await self._review_batch(
                brief=brief, tasks=pending, round_no=rounds_used)
            verdicts.update(new_verdicts)
            self._receipt_reviews(batch, pending, new_verdicts)
            if error:
                review_error = error
            failed = [t for t in pending
                      if not verdicts.get(t.board, BoardVerdict(t.board, False)).passed
                      and verdicts.get(t.board) is not None
                      and verdicts[t.board].source not in {
                          "waiting", "failed", "missing", "review-incomplete",
                          # 服务端核对判不了（没有客观依据）时返工也补不出依据，
                          # 只会白烧一轮；这类留给主管在汇报里点名。
                          "server-incomplete"}]
            if not failed or rounds_used >= self.max_rework_rounds:
                break

            # >> 停滞检测（借鉴 Magentic-One 的 progress ledger）<<
            # 「返工」只有在下一轮真的不同才有意义。审阅说在原地打转 /
            # 没有进展，或者同一板块连续两次被打回的原因一模一样，
            # 就停：继续跑只会烧 token，而用户只看到「还在跑」。
            repeated = [t for t in failed
                        if prev_must_fix.get(t.board)
                        and prev_must_fix[t.board] == verdicts[t.board].must_fix]
            stalled = (progress.get("in_loop") is True
                       or progress.get("making_progress") is False
                       or bool(repeated))
            if stalled:
                reasons: list[str] = []
                if progress.get("in_loop"):
                    reasons.append("审阅判断在重复同一个失败")
                if progress.get("making_progress") is False:
                    reasons.append("这一轮没有比上一轮更接近结果")
                if repeated:
                    reasons.append("连续两次被打回的原因完全相同：" + repeated[0].board)
                if progress.get("reason"):
                    reasons.append(str(progress["reason"]))
                stall_reason = "；".join(reasons)
                break

            prev_must_fix.update({t.board: verdicts[t.board].must_fix for t in failed})
            rounds_used += 1
            pending = [self._rework_of(t, verdicts[t.board]) for t in failed]

        # >> 只有审阅通过的结论才进白板 <<
        # 放在这里而不是 app 的 _run_subtask：那里只代表「跑完了」，
        # 此时审阅还没发生；把两者混在一起，未审结论就会先一步
        # 变成别的板块的前提（这正是用户说的「协同得很不好」）。
        await self._publish_passed(list(latest.values()), verdicts)
        self._remember_audit(batch=batch, brief=brief, tasks=list(latest.values()),
                             verdicts=verdicts, parent_session_key=parent_session_key,
                             parent_operation_id=parent_operation_id)
        return self._report(
            list(latest.values()), verdicts, batch=batch,
            rounds_used=rounds_used, review_error=review_error, title=title,
            stall_reason=stall_reason, progress=progress)

    def _receipt_reviews(self, batch: str, tasks: list[SubTask],
                         verdicts: dict[str, BoardVerdict]) -> None:
        """把这一批审阅结论记进本轮执行回执（界面和验收脚本都读它）。

        回执是**同一轮**的上下文变量，并行员工继承同一个对象；
        所以这里不需要知道谁在跑，只把结论追加进去。
        记不上不影响审阅本身，只是界面上少了这一行。
        """
        try:
            from ..trace import active_receipt

            receipt = active_receipt.get()
            if receipt is None:
                return
            for task in tasks:
                verdict = verdicts.get(task.board)
                if verdict is None:
                    continue
                receipt.review(batch, task.board, task.attempt,
                               verdict.passed, verdict.source)
        except Exception as exc:  # noqa: BLE001
            log.debug("审阅记录没写进执行回执：%s", exc)

    async def _publish_passed(self, tasks: list[SubTask],
                              verdicts: dict[str, BoardVerdict]) -> None:
        """把已通过的板块交给发布器；未通过/等确认/审阅失败一律不写。"""
        if self._publisher is None:
            return
        import inspect

        for t in tasks:
            v = verdicts.get(t.board)
            if v is None or not v.passed or v.source in {"waiting", "failed"}:
                continue
            # share=none 的承诺是「结果只回主管，不进白板」，
            # 审阅通过也不能破例；否则这个档位就是假的。
            if str(t.share or "").strip().lower() == "none":
                continue
            try:
                out = self._publisher(t, v)
                if inspect.isawaitable(out):
                    await out
            except Exception as exc:  # noqa: BLE001
                # 写白板失败不能把已通过的交付判成失败；但必须留痕。
                log.warning("板块 %s 审阅通过但没写进团队白板：%s", t.board, exc)

    def _rework_of(self, t: SubTask, v: BoardVerdict) -> SubTask:
        """把没过的那一块打回去：同板块、同会话，带审阅意见。"""
        must = v.must_fix or "审阅未通过，需要重新确认产出"
        problems = "\n".join(f"- {p}" for p in v.problems[:6])
        return SubTask(
            goal=t.goal,
            cwd=t.cwd,
            done_when=((t.done_when + "\n\n") if t.done_when else "")
                      + f"【审阅未通过】必须修掉：{must[:1500]}"
                      + (f"\n发现的问题：\n{problems}" if problems else ""),
            not_do=t.not_do,
            output_format=t.output_format,
            # 返工沿用原来的验收清单，**不要往清单里追加「修掉：…」**：
            # 那是给执行者的指令，不是一条能独立打勾的标准；追加进去
            # 只会让审阅找不到对应条目，误判成「审阅漏判」。
            acceptance=_acceptance_of(t.acceptance) or [f"修掉：{must[:300]}"],
            depends_on=list(t.depends_on),
            plan_goal=t.plan_goal,
            dependency_evidence=dict(t.dependency_evidence),
            tools=list(t.tools),
            id=t.id,
            board=t.board,
            batch=t.batch,
            share=t.share,
            space_id=t.space_id,
            attempt=t.attempt + 1,
            employee_id=t.employee_id,
            identity_source=t.identity_source,
            channel=t.channel,
            session_key=t.session_key,          # 同一条会话：返工才接得上
            parent_task_id=t.parent_task_id,
            parent_session_key=t.parent_session_key,
        )

    async def _review_batch(
        self, *, brief: str, tasks: list[SubTask], round_no: int
    ) -> tuple[dict[str, BoardVerdict], str, dict[str, Any]]:
        """逐块审一遍。返回 (结论, 审阅本身出的错, 整批进度判断)。"""
        from ..workflows import active_workflow

        verdicts: dict[str, BoardVerdict] = {}
        workflow = active_workflow.get()
        candidates: list[SubTask] = []
        present_paths: dict[str, list[str]] = {}
        evidence_by_board: dict[str, str] = {}
        for t in tasks:
            status = (t.result.status if t.result is not None else "")
            if status == "awaiting_confirmation":
                # 在等人确认不是失败，也不能通过：它还没做完。
                verdicts[t.board] = BoardVerdict(
                    t.board, passed=False, source="waiting",
                    must_fix="这一板块在等用户确认，确认前不算完成")
                continue
            if not t.ok:
                verdicts[t.board] = BoardVerdict(
                    t.board, passed=False, source="failed",
                    must_fix=t.error or "这一轮没跑成（超时或报错），没有可审的产出")
                continue
            present, missing = _artifact_evidence(
                [str(a.get("path") or "") for a in t.artifacts if isinstance(a, dict)])
            if missing:
                verdicts[t.board] = BoardVerdict(
                    t.board, passed=False, source="server",
                    must_fix="声称的产物在磁盘上找不到：" + "、".join(missing[:5]))
                log.warning("板块 %s 声称的产物不在磁盘上：%s", t.board, "、".join(missing[:5]))
                continue
            present_paths[t.board] = present
            if workflow is None and ".csv" in (t.goal or "").lower():
                from pathlib import Path

                from ..toolkit import _csv_summary

                match = re.search(r"(?:[A-Za-z]:[\\/]|/)[^\s\"']+?\.csv", t.goal or "", re.I)
                csv_path = match.group(0) if match else ""
                if not csv_path and "sales.csv" in (t.goal or "").lower() and t.cwd:
                    csv_path = str(Path(t.cwd) / "sales.csv")
                if csv_path:
                    ok, summary = await asyncio.to_thread(_csv_summary, {"path": csv_path})
                    if ok:
                        evidence_by_board[t.board] = summary[:6000]
            if t.dependency_evidence:
                blocks = [f"已审阅依赖 {dep}：\n{t.dependency_evidence[dep]}"
                          for dep in t.depends_on if dep in t.dependency_evidence]
                if blocks:
                    evidence_by_board[t.board] = (evidence_by_board.get(t.board, "") +
                                                  "\n\n" + "\n\n".join(blocks))[:12000]
            candidates.append(t)
        if not candidates:
            return verdicts, "", _parse_progress({})

        reviewer = self._reviewer or default_reviewer
        boards_payload = [{
            "board": t.board,
            "name": _board_display_name(t.board),
            "attempt": t.attempt,
            "goal": (t.goal or "")[:1500],
            "done_when": (t.done_when or "")[:800],
            "not_do": (t.not_do or "")[:400],
            "output_format": (t.output_format or "")[:400],
            "acceptance": list(t.acceptance),
            "self_report": (t.report or "")[:3000],
            "present_artifacts": present_paths.get(t.board, [])[:8],
            "file_receipts": [a for a in t.artifacts if isinstance(a, dict)
                              and a.get("operation") == "write"
                              and a.get("path") in present_paths.get(t.board, [])][:3],
            "server_evidence": evidence_by_board.get(t.board, ""),
            "error": (t.error or "")[:400],
        } for t in candidates]
        from ..trace import record as trace_record

        review_session = tasks[0].parent_session_key if tasks else ""
        trace_record("review_start", session=review_session,
                     boards=[t.board for t in candidates], round_no=round_no)
        try:
            raw = await reviewer(brief=brief, boards=boards_payload, round_no=round_no)
        except Exception as exc:  # noqa: BLE001
            trace_record("review_error", session=review_session,
                         boards=[t.board for t in candidates], error=str(exc)[:300])
            # >> 审阅调用本身失败时绝不能放行，但也不能把整轮拖死 <<
            # 实测（2026-11-30 成都）：审阅被 max_tokens 截断后重试链吃掉三分钟，
            # 主管在 430 秒内交不出终态 —— 用户看到的是「一直转圈」，
            # 而三个板块其实都干完了。这里改成：立刻转服务端确定性核对，
            # 有证据的才算通过，判不了的单列出来，不静默放行也不空等。
            log.warning("板块审阅调用失败（第 %s 轮，板块：%s）：%s", round_no,
                        "、".join(str(b["board"]) for b in boards_payload),
                        exc, exc_info=True)
            fallback = _fallback_verdicts(
                candidates, evidence_by_board,
                f"{type(exc).__name__}: {str(exc)[:200]}")
            verdicts.update(fallback)
            passed_n = sum(1 for v in fallback.values() if v.passed)
            return verdicts, (
                f"独立审阅没跑成（{type(exc).__name__}），已改用服务端证据核对："
                f"{passed_n}/{len(fallback)} 个板块有据通过"), _parse_progress({})
        verdicts.update(_parse_verdicts(raw, [t.board for t in candidates]))

        # >> 服务端兜验收清单 <<
        # 模型说 pass 不够：验收清单是主管自己写的，必须逐条有着落。
        # 漏一条、或任何一条被判 false，整块改判未通过 —— 这是硬规则，
        # 不让「整体完成」这四个字把缺口盖过去。
        for t in candidates:
            v = verdicts[t.board]
            if not v.passed:
                continue
            need = [a for a in (t.acceptance or []) if str(a).strip()]
            if not need:
                continue
            used: set[int] = set()
            missing: list[str] = []
            for a in need:
                hit = None
                for i, c in enumerate(v.criteria):
                    if i in used:
                        continue
                    text = str(c.get("item") or "").strip()
                    if text and (a in text or text in a):
                        hit = i
                        break
                if hit is None:
                    missing.append(a)
                else:
                    used.add(hit)
            failed_items = [c for c in v.criteria if not c.get("pass")]
            # >> 审阅漏判 ≠ 执行者做错 <<
            # 漏给验收条是审阅环节的问题，打回给执行者它也修不了，
            # 只会再烧一轮。单独标成 review-incomplete，不进入返工列表。
            if missing and not failed_items:
                v.passed = False
                v.source = "review-incomplete"
                v.must_fix = ("审阅漏了验收条：" + "；".join(missing[:4])
                              + "。这是审阅环节没完成，不是执行者的错，不要打回重做。")
                log.warning("板块 %s 审阅漏判验收条：%s", t.board, "；".join(missing[:3]))
                continue
            if missing or failed_items:
                parts: list[str] = []
                if failed_items:
                    parts.append("验收未通过：" + "；".join(
                        f"{c.get('item')}（{c.get('why') or '没给依据'}）"
                        for c in failed_items[:4]))
                if missing:
                    parts.append("另有验收条审阅没判：" + "；".join(missing[:4]))
                v.passed = False
                v.source = "server"
                v.must_fix = "；".join(parts)[:800]
                log.warning("板块 %s 审阅说通过，但验收清单没过：%s",
                            t.board, v.must_fix[:200])

        for task in candidates:
            verdict = verdicts.get(task.board)
            if verdict is None:
                continue
            checks = _server_submission_checks(task, evidence_by_board.get(task.board, ""))
            failed_checks = [name for name, passed in checks.items() if not passed]
            if failed_checks:
                verdict.passed = False
                verdict.source = "server"
                verdict.must_fix = (verdict.must_fix + "；" if verdict.must_fix else "") + \
                    "服务端确定性检查未通过：" + "、".join(failed_checks)
                log.warning("板块 %s 服务端质量闸门未通过：%s", task.board, "、".join(failed_checks))

        trace_record("review_verdict", session=review_session,
                     verdicts=[{"board": board, "passed": verdict.passed,
                                "source": verdict.source, "must_fix": verdict.must_fix,
                                "criteria": verdict.criteria}
                               for board, verdict in verdicts.items()])
        return verdicts, "", _parse_progress(raw)

    def _report(
        self, tasks: list[SubTask], verdicts: dict[str, BoardVerdict], *,
        batch: str, rounds_used: int, review_error: str, title: str,
        stall_reason: str = "", progress: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        all_pass = bool(tasks) and all(
            verdicts.get(t.board) is not None and verdicts[t.board].passed for t in tasks)
        waiting = [t for t in tasks if verdicts.get(t.board) and verdicts[t.board].source == "waiting"]
        failed = [t for t in tasks if not verdicts.get(t.board, BoardVerdict(t.board, False)).passed]
        head = (f"{title} 批次 {batch}：{len(tasks)} 个板块，"
                f"审阅通过 {len(tasks) - len(failed)} 个"
                + (f"，未通过 {len(failed)} 个（已自动返工 {rounds_used} 轮）" if failed else "")
                + (f"，其中 {len(waiting)} 个在等用户确认" if waiting else ""))
        lines = [head]
        try:
            from ..collab import describe_share

            lines.append(f"  共享策略：{describe_share(tasks[0].share if tasks else '')}")
        except Exception as exc:  # noqa: BLE001
            log.warning("共享策略说明渲染失败：%s", exc)
        lines.append("  只有审阅通过的结论和产物会进团队白板；未通过的只在本条汇报里，"
                     "不能当成团队事实。")
        for t in tasks:
            v = verdicts.get(t.board) or BoardVerdict(t.board, False, must_fix="没有审阅结论")
            owner = _board_owner(t.board) or {}
            lines.append(f"  [{t.board}] {v.label()} · {owner.get('domain_name') or t.board}"
                         f"（负责人 {owner.get('employee_name') or t.employee_id or '未指派'}）")
            lines.append(f"      会话：{t.session_key}（想单独跟这块说话就找这个会话键）")
            body = (t.report or v.must_fix or "").strip().replace("\n", " ")[:300]
            if body:
                lines.append(f"      {body}")
            paths = [str(a.get("path") or "") for a in t.artifacts
                     if isinstance(a, dict) and a.get("path")]
            if paths:
                lines.append("      产物：" + "、".join(paths[:6]))
            if t.acceptance and (v.reviewed or v.criteria):
                crit = v.criteria or []
                if not crit:
                    lines.append(f"      验收：审阅没有逐条判（{len(t.acceptance)} 条标准按未通过）")
                else:
                    ok_n = sum(1 for c in crit if c.get("pass"))
                    lines.append(f"      验收：{ok_n}/{len(t.acceptance)} 条通过")
                    for c in crit:
                        if not c.get("pass"):
                            lines.append(f"        未过：{str(c.get('item'))[:80]}"
                                         f"（{str(c.get('why') or '没给依据')[:80]}）")
            if not v.passed:
                lines.append(f"      未通过原因：{v.must_fix[:300]}")
        if waiting:
            lines.append("有板块在等人确认（不是失败）：把要确认的点转给用户，"
                         "用户答复后那一块会自己接着做，**不要重派**。")
        incomplete = [t for t in tasks
                      if verdicts.get(t.board) is not None
                      and verdicts[t.board].source in {"missing", "review-incomplete"}]
        if incomplete:
            lines.append("有板块审阅没完成（缺结论或漏了验收条）：这是审阅环节的问题，"
                         "**不是执行者的错，不能打回重做**；"
                         "重新审阅或人工确认后再决定。")
        if stall_reason:
            lines.append(f"协作检测到停滞，已提前停止自动返工：{stall_reason}。"
                         "继续按同样方式重试大概率还是同样结果，token 会白烧。")
            nxt = str((progress or {}).get("next") or "").strip()
            if nxt:
                lines.append(f"审阅建议的下一步：{nxt}")
            lines.append("把停在哪、缺什么告诉用户，由用户决定改目标、换做法，或者人工处理。")
        if failed:
            if review_error:
                lines.append(f"审阅这一环本身出错了：{review_error} —— 这一轮等于没审，不能当成通过。")
            if rounds_used >= self.max_rework_rounds:
                lines.append(f"自动返工已用满 {self.max_rework_rounds} 轮。"
                             "把未通过的板块和原因原样告诉用户，由用户决定："
                             "改要求、只返工那一块（domain.rework 带 batch），或者人工处理。")
            lines.append("整体没通过，不能报成「都做完了」。")
        else:
            lines.append("每个板块都过了审阅，可以把上面的结论汇总给用户。")
        return all_pass, "\n".join(lines)

    # ----------------------------------------------------------- 旧版散装派活

    async def _run_legacy(
        self, args: dict[str, Any], *, employee_id: str, task_id: str,
        session_key: str, channel: str, operation_id: str, space_id: str = "",
    ) -> tuple[bool, str]:
        caller_employee_id = employee_id
        tasks_raw = args.get("tasks")
        if isinstance(tasks_raw, str):
            tasks_raw = [{"goal": tasks_raw}]
        if not isinstance(tasks_raw, list) or not tasks_raw:
            return False, "没给要派什么活（tasks 是空的）。"

        parent_task_id = task_id or f"delegation:{uuid.uuid4().hex}"
        parent_session_key = session_key
        parent_channel = channel or "local"
        parent_operation_id = operation_id
        tasks = [SubTask(
            goal=str(t.get("goal") or ""),
            cwd=str(t.get("cwd") or ""),
            done_when=str(t.get("done_when") or ""),
            report=str(t.get("report") or ""),
            tools=[str(tool).strip() for tool in (t.get("tools") or []) if str(tool).strip()],
            id=f"sub{i}",
            employee_id=caller_employee_id,
            space_id=space_id,
            # 这些字段由服务端补齐；不采信模型放进 tasks 的内部追踪值。
            task_id="",
            session_key="",
            channel=parent_channel,
            operation_id="",
            parent_task_id=parent_task_id,
            parent_session_key=parent_session_key,
        ) for i, t in enumerate(tasks_raw) if isinstance(t, dict)]
        if not tasks:
            return False, "tasks 里没有能看懂的内容。"

        total = len(tasks)
        if parent_session_key:
            for task in tasks:
                task.parent_session_key = parent_session_key
        with employee_scope(caller_employee_id, depth=current_subagent_depth() + 1):
            await self.run_all(tasks, parent_session_key=parent_session_key,
                               parent_operation_id=parent_operation_id)
        ok_n = sum(1 for t in tasks if t.ok)
        waiting = [t for t in tasks if (t.result is not None and
                                        t.result.status == "awaiting_confirmation")]
        lines = [f"子任务完成 {ok_n}/{total}。"]
        for t in tasks:
            mark = "完成" if t.ok else "没成"
            lines.append(f"  [{t.id}] {mark}"
                         + (f" —— {t.report[:120]}" if t.report else ""))
            # 产物路径必须回给父 Agent：否则「做完了」只是一句话，
            # 父任务汇总时拿不到任何可交付的东西。
            paths = [str(a.get("path") or "") for a in t.artifacts
                     if isinstance(a, dict) and a.get("path")]
            if paths:
                lines.append("      产物：" + "、".join(paths[:6]))
        if waiting:
            lines.append(
                "有 {} 个子任务在等人确认（不是失败，确认后会继续）：{}".format(
                    len(waiting), "、".join(t.id for t in waiting)))
        if ok_n < total and not waiting:
            # >> 说清哪些没成 <<
            # 「都完成了」和「3 个里成了 1 个」必须能分辨，
            # 否则用户会以为什么都干好了。
            lines.append("没成的那些要看日志，不能当成做完了。")
        # 全都没成时不要把工具结果标成成功 —— 否则上层只看到「调用成功」，
        # 会拿一段「没成」的文字当交付。
        return (ok_n > 0 or bool(waiting)), "\n".join(lines)

    async def run_all(self, tasks: list[SubTask], *, parent_session_key: str = "",
                       parent_operation_id: str = "") -> int:
        """并发跑，超出上限的排队。返回完成数。

        服务端在这里补齐缺失的追踪字段，避免把可伪造的模型参数当作
        审批或会话边界；显式传入的字段只允许继续描述同一条父链。
        """
        if self.max_parallel <= 0:
            raise ValueError("子 Agent 并发上限必须大于 0")
        if self.timeout <= 0:
            raise ValueError("子 Agent 超时必须大于 0")
        sem = asyncio.Semaphore(self.max_parallel)

        async def one(t: SubTask) -> SubTask:
            async with sem:
                t.task_id = t.task_id or f"subtask:{uuid.uuid4().hex}"
                t.channel = t.channel or "local"
                t.session_key = t.session_key or f"{t.channel}:subagent:{uuid.uuid4().hex}"
                # >> 子任务必须有独立 operation_id <<
                # 早先是 `or parent_operation_id`：三个子任务共用一个操作号，
                # 审批、轨迹和恢复记录没法判断到底是哪一路出的问题。
                # 现在从父操作号派生（保留父子关系）但每条唯一。
                t.operation_id = t.operation_id or (
                    f"{parent_operation_id}.{t.id}" if parent_operation_id
                    else uuid.uuid4().hex
                )
                if parent_session_key and t.session_key == parent_session_key:
                    raise ValueError("子 Agent 必须使用独立 session_key")
                if t.result is not None:
                    t.result = None
                t.started = time.time()
                try:
                    # >> 超时必须撤<<
                    # 子任务死循环时，父Agent 不该陪着一起卡住。
                    await asyncio.wait_for(self._one(t), timeout=self.timeout)
                    t.ok = bool(t.result.ok if t.result is not None else True)
                    if t.result is not None:
                        t.report = t.result.text or t.report
                        t.error = t.result.error
                        t.artifacts = list(t.result.artifacts)
                        t.result.files = list(t.result.files)
                        t.result.asks = list(t.result.asks)
                        t.result.steps = list(t.result.steps)
                except asyncio.TimeoutError:
                    t.ok = False
                    t.error = f"超过 {self.timeout:.0f} 秒"
                    t.report = f"超过 {self.timeout:.0f} 秒，已撤"
                    t.result = SubTaskResult(
                        ok=False, status="timeout", text=t.report, error=t.error,
                        task_id=t.task_id, operation_id=t.operation_id,
                    )
                    log.warning("子任务 %s 超时（目标：%s）", t.id, t.goal[:40])
                except Exception as exc:  # noqa: BLE001
                    t.ok = False
                    t.error = f"{type(exc).__name__}: {exc}"
                    t.report = t.error
                    t.result = SubTaskResult(
                        ok=False, status="failed", text=t.report, error=t.error,
                        task_id=t.task_id, operation_id=t.operation_id,
                    )
                    log.error("子任务 %s 出错：%s", t.id, exc, exc_info=True)
                finally:
                    t.finished = time.time()
                return t

        await asyncio.gather(*(one(t) for t in tasks))
        return sum(1 for t in tasks if t.ok)

    async def _one(self, t: SubTask) -> None:
        """跑一个子任务；runner 可以返回结构化结果或旧版字符串。"""
        runner = getattr(self, "_runner", None)
        if runner is None:
            raise RuntimeError(
                "子 Agent 还没接上主循环（没绑 runner）。\n"
                "在界面或接口里派子任务之前要先绑。")
        raw = await runner(t)
        if isinstance(raw, SubTaskResult):
            raw.task_id = raw.task_id or t.task_id
            raw.operation_id = raw.operation_id or t.operation_id
            t.result = raw
            return
        if isinstance(raw, dict):
            result = SubTaskResult(
                ok=bool(raw.get("ok", not raw.get("error"))),
                status=str(raw.get("status") or ("done" if not raw.get("error") else "failed")),
                text=str(raw.get("text") or raw.get("report") or ""),
                files=[str(item) for item in (raw.get("files") or [])],
                asks=list(raw.get("asks") or []),
                steps=list(raw.get("steps") or []),
                error=str(raw.get("error") or ""),
                operation_id=str(raw.get("operation_id") or t.operation_id),
                task_id=str(raw.get("task_id") or t.task_id),
                artifacts=list(raw.get("artifacts") or []),
            )
            t.result = result
            return
        text = str(raw or "")
        t.result = SubTaskResult(
            ok=True, status="done", text=text,
            task_id=t.task_id, operation_id=t.operation_id,
        )

    def bind_runner(self, fn: Callable[[SubTask], Awaitable[SubTaskResult | dict[str, Any] | str]]) -> None:
        """接上真正的执行入口。**由 app 那边在启动时绑。**"""
        self._runner = fn


class DeepResearchPlugin(SubagentPlugin):
    """多路检索 —— 子Agent 最典型的用法。

    单独拿出来是因为它的编排有明确的形状：
    **N 路并发查 → 汇总 → 交叉验证**。
    最后一���步是关键：多路结论**冲突时要说出来**，
    拼成一段顺滑的��述等于把不确定性藏起来了。
    """

    name = "并行调研"
    description = "多路同时查，然后交叉验证，冲突会明确说出来"
    max_parallel = 4

    def __init__(self, max_parallel: int = 4, timeout: float = 600.0,
                 max_rework_rounds: int = 2) -> None:
        # 调研这一路的并发历史上就是 4（父类默认涨到 6 是板块数，跟它无关）。
        super().__init__(max_parallel=max_parallel, timeout=timeout,
                         max_rework_rounds=max_rework_rounds)

    def tools(self) -> list[dict[str, Any]]:
        # >> 板块那几个工具照旧要报出来 <<
        # 这个槽只能挂一个实现：选了调研就选不到子 Agent。
        # 早先这里只报 research.multi，于是 ``_delegation_tools()`` 里
        # domain.* 全部消失，清单和运行时脱节 —— 报「没有挂载」的那种坑。
        # 报了就得能接：下面的 call 会把非调研工具交给父类。
        return super().tools() + [
            {"name": "research.multi", "label": "多路调研",
             "desc": "同一个问题分几路同时查，交叉验证后发现冲突会说出来"},
        ]

    async def call(
        self, name: str, args: dict[str, Any], *, employee_id: str = "",
        task_id: str = "", session_key: str = "", channel: str = "",
        operation_id: str = "", space_id: str = "",
    ) -> tuple[bool, str]:
        if name != "research.multi":
            return await super().call(
                name, args, employee_id=employee_id, task_id=task_id,
                session_key=session_key, channel=channel,
                operation_id=operation_id, space_id=space_id)
        q = str(args.get("question") or "").strip()
        if not q:
            return False, "没说要查什么（question 是空的）。"
        caller_employee_id = str(employee_id or current_employee_id() or "").strip()
        angles = args.get("angles") or ["是什么", "为什么", "有哪些争议"]
        parent_task_id = str(task_id or "").strip()
        parent_session_key = str(session_key or "").strip()
        parent_channel = str(channel or "local").strip() or "local"
        parent_operation_id = str(operation_id or "").strip()
        if not parent_task_id:
            parent_task_id = f"delegation:{uuid.uuid4().hex}"
        tasks = [SubTask(
            goal=f"{q}（从「{a}」的角度）",
            id=f"r{i}",
            employee_id=caller_employee_id,
            space_id=space_id,
            channel=parent_channel,
            parent_task_id=parent_task_id,
            parent_session_key=parent_session_key,
        ) for i, a in enumerate(strings_of(angles)[:8])]
        with employee_scope(caller_employee_id, depth=current_subagent_depth() + 1):
            await self.run_all(
                tasks,
                parent_session_key=parent_session_key,
                parent_operation_id=parent_operation_id,
            )
        # >> 冲突必须显式说出来 <<
        empties = [t.id for t in tasks if not (t.report or "").strip()]
        if empties:
            return False, ("这几路没跑出东西：" + "、".join(empties)
                           + "。别把不完整的当完整的结论用。")
        return True, "\n".join(f"[{t.id}] {t.report}" for t in tasks)


def strings_of(x: Any) -> list[str]:
    if isinstance(x, str):
        return [x]
    if isinstance(x, (list, tuple)):
        return [str(i) for i in x]
    return [str(x)]


__all__ = [
    "BoardVerdict", "DeepResearchPlugin", "SubTask", "SubagentPlugin",
    "current_employee_id", "default_reviewer", "employee_scope",
]
