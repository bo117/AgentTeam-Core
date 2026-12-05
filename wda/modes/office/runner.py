"""办公任务执行器：自然语言 -> 结构化操作序列 -> 本地执行 -> 校验。

为什么不让 AI 直接操作 Excel/PPT 界面
------------------------------------
用户明确要求，也是唯一正确的做法：
  - UI 自动化慢一个数量级，还受窗口焦点、弹窗、分辨率影响，随时崩
  - openpyxl / python-pptx 是纯内存操作，快且可重复
  - 出了错能重跑，UI 操作出错不可重放

所以这里的职责分工是：
  **AI 只做两件事 —— 解析指令、校验结果；真正的活全在本地 Python 里干。**
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from ...ai.client import extract_json, get_ai
from ...ai.prompts import OFFICE_PLANNER_SYSTEM, OFFICE_VERIFY_SYSTEM
from ...config import ROOT, WORKSPACE_DIR, get_config
from ...logging_setup import get_logger
from ..system.desktop_ops import OpResult
from . import excel_ops, ppt_ops

log = get_logger("office.runner")


# ------------------------------------------------------------------ 计划


@dataclass
class OfficePlan:
    ops: list[dict] = field(default_factory=list)
    summary: str = ""
    #: 信息不足时向用户反问
    need_input: str = ""
    #: 规划本身失败（AI 不可用等）
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and (bool(self.ops) or bool(self.need_input))


async def plan(text: str, history: list[dict] | None = None, context: str = "",
               uid: str = "", employee_id: str = "") -> OfficePlan:
    """把需求翻译成操作序列。"""
    ai = get_ai()

    # 没有模型就别硬试 —— 试了只会拿到一段文不对题的错误。
    # 直接把「现在能做什么、缺什么」讲清楚。
    if not ai.endpoint.ready:
        return OfficePlan(error=(
            "这个需求需要模型来理解，但现在没有可用的 API Key。\n\n"
            "不用模型也能做的事情：\n"
            "  ▸ 看看 <文件名>              读结构\n"
            "  ▸ 预览 <文件名>              看前几行数据\n"
            "  ▸ 数一下 <文件名> 有多少行\n\n"
            "把 Key 填进 配置/配置.yaml 的 ai.api_key 之后，"
            "汇总、去重、合并、生成 PPT 这些复杂需求就能用了。"
        ))

    system = OFFICE_PLANNER_SYSTEM
    if context:
        system += f"\n\n## 当前可用文件\n{context}"
    # 档案 + 技能必须在最前面 —— 「启动方式别用 .bat」这类规定
    # 就是要在规划阶段生效，否则它会照着自己的习惯生成 .bat
    if uid:
        from ...preamble import with_preamble

        system = with_preamble(system, uid, text, employee_id=employee_id)

    msgs: list[dict] = [{"role": "system", "content": system}]
    if history:
        msgs.extend(history[-6:])
    msgs.append({"role": "user", "content": text})

    try:
        data = await ai.chat_json(msgs, temperature=0.1)
    except Exception as exc:  # noqa: BLE001
        log.warning("规划失败：%s", exc)
        return OfficePlan(error=f"没能理解这个办公需求（{exc}）。换个说法，或者告诉我具体是哪个文件。")

    ops = data.get("ops") or []
    if not isinstance(ops, list):
        ops = []

    cleaned: list[dict] = []
    for op in ops:
        if not isinstance(op, dict):
            continue
        name = str(op.get("op") or op.get("action") or "").strip()
        if not name:
            continue
        params = {k: v for k, v in op.items() if k not in ("op", "action")}
        cleaned.append({"op": name, "params": params})

    return OfficePlan(
        ops=cleaned,
        summary=str(data.get("summary", ""))[:200],
        need_input=str(data.get("need_input", ""))[:300],
    )


# ------------------------------------------------------------------ 执行


def _dispatch_one(op: str, params: dict) -> OpResult:
    # >> codegen 必须排在最前面判 <<
    # `excel.codegen` 以 "excel." 开头，原来被第一个分支吃掉，
    # 于是 excel_ops 报「不支持的 Excel 操作：excel.codegen」，
    # 真正的 run_codegen 分支成了**永远走不到的死代码**。
    # 后果：所有需要写代码生成文件的任务（这是固定操作清单之外唯一的出路）
    # 100% 在第一步失败 —— 用户看到的就是「让它正常跑一个任务都跑不了」。
    # 判据要按「具体 op 名」优先于「前缀」，不是按书写顺序碰运气。
    if op in ("excel.codegen", "ppt.codegen", "codegen"):
        return run_codegen(str(params.get("code", "")), str(params.get("explain", "")))
    if op.startswith("excel."):
        return excel_ops.dispatch(op, params)
    if op.startswith("ppt."):
        return ppt_ops.dispatch(op, params)
    return OpResult(False, f"不认识的操作：{op}")


def execute_sync(ops: list[dict]) -> list[tuple[str, OpResult]]:
    """顺序执行。串行是刻意的——后一个操作常常依赖前一个的产物。"""
    results: list[tuple[str, OpResult]] = []
    for item in ops:
        op = item["op"]
        params = item.get("params") or {}
        t0 = time.perf_counter()
        try:
            res = _dispatch_one(op, params)
        except Exception as exc:  # noqa: BLE001
            log.error("操作 %s 异常：%s", op, exc, exc_info=True)
            res = OpResult(False, f"{op} 出错：{exc}")
        cost = (time.perf_counter() - t0) * 1000
        log.info("执行 %s -> %s (%.0fms)", op, "ok" if res.ok else "fail", cost)
        results.append((op, res))
        if not res.ok:
            break  # 前一步失败，后续步骤大概率也没意义，停下来给用户看
    return results


async def execute(ops: list[dict]) -> list[tuple[str, OpResult]]:
    """放到线程池执行，不阻塞事件循环（微信侧还要继续收发消息）。"""
    return await asyncio.to_thread(execute_sync, ops)


# ------------------------------------------------------------------ 代码生成沙箱

#: 允许 import 的模块白名单
_ALLOWED_IMPORTS = {
    "openpyxl", "pptx", "pandas", "numpy", "pathlib", "json", "csv", "re",
    "math", "datetime", "collections", "itertools", "statistics", "decimal",
    "fractions", "random", "string", "textwrap", "typing", "dataclasses",
    "functools", "operator", "copy", "uuid", "hashlib", "base64", "io", "os.path",
}

#: 明确禁止的调用（哪怕 import 白名单放过了 os，也不许用这些）
# >> 禁用调用必须按「限定名」判，不能按裸方法名判 <<
# 2026-10-21 实测：原表里连 `replace` / `run` / `call` / `link` / `vars`
# 这种**裸方法名**都禁，结果是生成代码里任何 `"a b".replace(" ", "")`
# 都被判违规 —— 用户看到「生成的代码没通过安全审计：不允许调用 replace()」，
# 一个再普通不过的字符串处理都过不去。同理 `mkdir()` 被禁，
# 任何要建子目录的任务直接死。
#
# 判据改成两层：
#   · 裸名 → 只拦真正危险的**内置**函数（eval/exec/compile/__import__ 这类）
#   · 限定名 → 按 os./subprocess./shutil./socket. 前缀拦破坏性操作
# 破坏性操作（删、改权限、起进程、联网）依旧全拦；建目录/改名放行 ——
# 它们只是「把文件放到该在的地方」，不毁数据，且脚本跑在独立子进程里。
_FORBIDDEN_BARE = {
    "eval", "exec", "compile", "__import__",
    "globals", "locals", "vars", "setattr", "delattr", "getattr",
}

#: (前缀, 方法名) —— 命中即拦
_FORBIDDEN_ATTRS = {
    ("os", "system"), ("os", "popen"), ("os", "exec"), ("os", "spawn"),
    ("os", "fork"), ("os", "kill"), ("os", "remove"), ("os", "unlink"),
    ("os", "rmdir"), ("os", "removedirs"), ("os", "chmod"), ("os", "chown"),
    ("shutil", "rmtree"), ("shutil", "move"), ("shutil", "copy"),
    ("subprocess", "Popen"), ("subprocess", "run"), ("subprocess", "call"),
    ("subprocess", "check_output"), ("subprocess", "check_call"),
    ("socket", "socket"), ("socket", "create_connection"),
    ("urllib", "urlopen"), ("ctypes", "CDLL"),
}

#: 只按方法名拦的（这些名字基本只出现在危险场景，且没有同名的高频正常用法）
_FORBIDDEN_NAMES = {
    "Popen", "check_output", "check_call", "rmtree", "removedirs",
    "create_connection", "urlopen", "CDLL",
}

_FORBIDDEN_PATTERNS = [
    re.compile(r"\bsubprocess\b"),
    re.compile(r"\bos\s*\.\s*system\b"),
    re.compile(r"\bshutil\b"),
    re.compile(r"\bctypes\b"),
    re.compile(r"\bpickle\b"),
    re.compile(r"\b__\w+__"),
]


class CodegenBlocked(RuntimeError):
    pass


def audit_code(code: str) -> list[str]:
    """静态审计生成的代码。返回问题列表，空列表表示放行。"""
    issues: list[str] = []

    for pat in _FORBIDDEN_PATTERNS:
        if pat.search(code):
            issues.append(f"出现禁用写法：{pat.pattern}")

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"语法错误：{exc}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in _ALLOWED_IMPORTS:
                    issues.append(f"不允许导入 {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top and top not in _ALLOWED_IMPORTS:
                issues.append(f"不允许导入 {node.module}")
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name):
                if fn.id in _FORBIDDEN_BARE:
                    issues.append(f"不允许调用 {fn.id}()")
            elif isinstance(fn, ast.Attribute):
                name = fn.attr
                # 取接收者最外层名字：os.path.rmtree -> "os"
                base = fn.value
                while isinstance(base, ast.Attribute):
                    base = base.value
                owner = base.id if isinstance(base, ast.Name) else ""
                if (owner, name) in _FORBIDDEN_ATTRS or name in _FORBIDDEN_NAMES:
                    issues.append(f"不允许调用 {owner + '.' if owner else ''}{name}()")

    return issues


def run_codegen(code: str, explain: str = "", timeout: int = 180) -> OpResult:
    """在独立子进程里跑 AI 生成的代码。

    为什么是子进程而不是 exec：
      - 崩了不会带走主进程
      - 超时可以直接杀
      - 静态审计 + 进程隔离 = 双保险
    """
    if not code.strip():
        return OpResult(False, "没有可执行的代码。")

    if not get_config().office.allow_codegen:
        return OpResult(False, "配置里关闭了代码生成模式，只能使用结构化指令。")

    issues = audit_code(code)
    if issues:
        log.warning("代码审计不通过：%s", issues)
        return OpResult(
            False,
            "生成的代码没通过安全审计，已拒绝执行：\n"
            + "\n".join(f"  · {i}" for i in issues[:5]),
        )

    # 统一工作目录：生成的文件都落在 workspace
    code = f"# 自动生成，仅在本机执行\nimport os\nos.chdir(r'{WORKSPACE_DIR}')\n" + code

    tmp_dir = WORKSPACE_DIR / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, script_name = tempfile.mkstemp(suffix=".py", dir=str(tmp_dir))
    script = Path(script_name)
    try:
        script.write_text(code, encoding="utf-8")
    finally:
        import os as _os

        _os.close(fd)

    proc: subprocess.CompletedProcess[bytes] | None = None
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            timeout=timeout,
            cwd=str(WORKSPACE_DIR),
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        out = (proc.stdout or b"").decode("utf-8", "replace")
        err = (proc.stderr or b"").decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return OpResult(False, f"代码执行超时（{timeout}s），已强制终止。")
    except Exception as exc:  # noqa: BLE001
        return OpResult(False, f"代码启动失败：{exc}")
    finally:
        script.unlink(missing_ok=True)

    if proc is None:
        return OpResult(False, "代码没有产生执行结果。")

    if proc.returncode != 0:
        tail = (err or out).strip().splitlines()[-8:]
        return OpResult(False, "代码执行失败：\n```\n" + "\n".join(tail) + "\n```")

    # 从 stdout 里抓出生成的文件路径，用于回传
    files = re.findall(r"(?:^|\s)([A-Za-z]:\\[^\s\"']+\.(?:xlsx|xlsm|pptx|pdf|csv))", out)
    files += [str(p) for p in WORKSPACE_DIR.glob("*.xlsx") if p.stat().st_mtime > time.time() - 120]
    files = list(dict.fromkeys(files))[:5]

    text = out.strip()[:800] or "执行完成。"
    if explain:
        text = f"{explain}\n{text}"
    return OpResult(True, text, files=files, data={"stdout": out[:3000]})


# ------------------------------------------------------------------ 校验


async def verify(requirement: str, results: list[tuple[str, OpResult]],
                 *, uid: str = "", employee_id: str = "") -> tuple[bool, str]:
    """让 AI 复核「用户要的」和「实际做出来的」是否一致。"""
    if not results:
        return False, "没有任何操作被执行。"

    # 本地先做一轮客观判定
    failed = [(op, r) for op, r in results if not r.ok]
    if failed:
        op, r = failed[0]
        return False, r.text or f"{op} 执行失败。"

    ai = get_ai()
    if not ai.endpoint.ready:
        # 没 AI 就只做客观汇总
        return True, "\n".join(r.text for _, r in results if r.text)[:1500]

    digest = []
    for op, r in results:
        files = "、".join(Path(f).name for f in r.files) or "无"
        digest.append(f"- {op}: {'成功' if r.ok else '失败'}｜产出文件：{files}｜说明：{r.text[:200]}")

    verify_system = OFFICE_VERIFY_SYSTEM
    if uid:
        from ...preamble import with_preamble

        # 校验步只判「这批结果符不符合需求」，它拿不到工具：
        # 板块协作和聊天室的说明对它没有意义，
        # 带上反而可能让它去调一个根本不存在的工具（然后被判成校验失败）。
        verify_system = with_preamble(
            verify_system, uid, requirement, employee_id=employee_id,
            with_domains=False, with_forum=False,
        )
    msgs = [
        {"role": "system", "content": verify_system},
        {"role": "user", "content": f"用户需求：{requirement}\n\n执行结果：\n" + "\n".join(digest)},
    ]
    # 校验也要看档案：用户可能有「不要生成 .bat」这类硬性要求需要核对
    try:
        data = await ai.chat_json(msgs, temperature=0.0)
        return bool(data.get("ok", True)), str(data.get("message", "")).strip() or "已完成。"
    except Exception as exc:  # noqa: BLE001
        log.debug("校验调用失败，退回客观汇总：%s", exc)
        return True, "\n".join(r.text for _, r in results if r.text)[:1500]


# ------------------------------------------------------------------ 工作区上下文


def workspace_context(limit: int = 15) -> str:
    """告诉 AI workspace 里现在有哪些文件，减少「找不到文件」的来回。"""
    lines: list[str] = []
    try:
        items = sorted(
            WORKSPACE_DIR.glob("*.*"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for p in items[:limit]:
            if p.name.startswith("."):
                continue
            lines.append(f"  - {p.name}  ({p.stat().st_size // 1024}KB)")
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(lines) if lines else "  （workspace 目前是空的）"
