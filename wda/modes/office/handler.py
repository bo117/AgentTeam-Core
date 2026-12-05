"""办公模式（最高优先级）：Excel / PPT 的读写、生成、分析、转换。

关键设计
--------
**AI 只解析指令 + 校验结果；真正的文件处理全部由本地 openpyxl / python-pptx 完成。**
用户明确要求过这一点，也是性能与稳定性的唯一解。

上下文续接
----------
办公任务常常是多轮的：「看看这个表」→「按地区汇总」→「再加个饼图」。
所以 session 里保留 ``context_file`` 与 ``last_files``，
让「这个表」「那个文件」这种指代能解析到具体文件。
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from ...ask import MAX_OPTIONS as MAX_ASK_OPTIONS, parse_ask
from ...config import INBOX_DIR
from ...logging_setup import get_logger
from ...schemas import AgentResult, Attachment, Mode
from ...textfmt import notice
from ..base import ModeContext
from ..system.desktop_ops import OpResult
from . import excel_ops, ppt_ops, runner

log = get_logger("mode.office")

#: 快路：不需要 AI 规划就能确定的指令
_FAST: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(数一下|多少行|几行|行数统计)", re.I), "count"),
    (re.compile(r"(看看|读一下|打开|查看|结构|有什么表|几个表|多少行|多少列|几页)", re.I), "inspect"),
    (re.compile(r"(预览|前几行|看看数据|长什么样|sample)", re.I), "preview"),
    (re.compile(r"(导出|转成|另存为).{0,6}pdf", re.I), "pdf"),
    # 放最后：「按地区汇总后导出 PDF」应该走 pdf，不能被分组截胡。
    (re.compile(r"按.{1,24}(汇总|统计|求和|分组|透视)", re.I), "group"),
]

_SUFFIX_KIND = {
    ".xlsx": "excel", ".xlsm": "excel", ".xls": "excel", ".csv": "excel",
    ".pptx": "ppt", ".ppt": "ppt", ".ppsx": "ppt",
}

#: 「从零创建」类需求 —— 这类不需要先有文件
_CREATE_HINT = re.compile(
    r"(新建|创建|生成一份|做一份|做一个|做个|写一份|根据.{0,12}(大纲|内容|材料|资料))",
    re.I,
)
#: 指的是已经存在的东西
_REFER_HINT = re.compile(r"(这个|那个|这张|那张|这份|它|该表|上面|刚才|之前)")
#: 需要对已有文件做的操作
_FILE_OP_HINT = re.compile(
    r"(去重|汇总|统计|求和|排序|筛选|合并|清洗|透视|改为|改成|加一列|加个|删掉|"
    r"导成|导出|转换成|看看|读一下|打开|分析|数一下|多少行|预览)",
    re.I,
)


def _needs_existing_file(text: str) -> bool:
    """判断这句话是不是「针对某个已有文件」说的。

    分清楚很关键：
      ·「看看这个表」        -> 必须有文件，找不到就直接问，别去问模型
      ·「根据大纲做一份PPT」 -> 创建任务，本来就没有源文件
    """
    if _CREATE_HINT.search(text):
        return False
    return bool(_REFER_HINT.search(text) or _FILE_OP_HINT.search(text))


#: 「导出到哪儿」的几种自然说法。只取紧跟在动词后面的那一段，
#: 不贪吃整句 —— 「导出成 PDF 放到回传区，顺便看下大小」应该只拿到「回传区」。
_PDF_OUT = re.compile(
    r"(?:放到|放在|存到|导出到|保存到|输出到)\s*([^\s，。；、,;]+)"
)


def _pdf_out_dir(text: str) -> str:
    m = _PDF_OUT.search(text or "")
    return m.group(1) if m else ""


#: 「按地区汇总金额」的两种断句：分组列在前，汇总列在动作词后面。
_GROUP = re.compile(r"按\s*(.{1,24}?)\s*(?:汇总|统计|求和|分组|透视)")
#: 「存成 汇总.xlsx」这类输出名。只认 .xlsx，别把 pdf 混进来。
_OUTFILE = re.compile(
    r"(?:存成|存为|保存成|保存为|另存为|输出成|导出成|生成)\s*([^\s，。；、,;]+?\.xlsx)",
    re.I,
)


def _group_plan(text: str, headers: list[str]) -> tuple[str, list[str]] | None:
    """从一句话里对齐出「按哪列分、汇总哪列」。

    用真实表头去匹配，而不是让模型猜列名：
    「按地区汇总金额」里的「地区」「金额」必须真的是表头，
    否则宁可不走快路，交给 AI 去问用户。
    """
    m = _GROUP.search(text or "")
    if not m or not headers:
        return None
    group_text = m.group(1)
    index = next((h for h in headers if h and h in group_text), "")
    if not index:
        return None
    after = (text or "")[m.end():]
    values = [h for h in headers if h != index and h and h in after]
    if not values:
        # 有人会说「按地区汇总」但把列名写在前面：「金额按地区汇总」
        values = [h for h in headers if h != index and h and h in text]
    if not values:
        return None
    return index, values[:3]


def _available_files(limit: int = 12) -> list[str]:
    """当前手边可处理的文件，用于向用户回问。"""
    from ...config import INBOX_DIR, WORKSPACE_DIR

    out: list[str] = []
    for base in (WORKSPACE_DIR, INBOX_DIR):
        try:
            for p in sorted(base.glob("*.*"), key=lambda q: q.stat().st_mtime, reverse=True):
                if p.name.startswith(".") or p.suffix.lower() not in _SUFFIX_KIND:
                    continue
                if p.name not in out:
                    out.append(p.name)
                if len(out) >= limit:
                    return out
        except OSError:
            continue
    return out


class OfficeMode:
    name = "office"

    async def handle(self, ctx: ModeContext) -> AgentResult:
        text = ctx.text.strip()
        employee_id = str(getattr(ctx, "employee_id", "") or "").strip()
        if employee_id:
            from ...device_skills import employee_context

            employee = employee_context(employee_id)
            if employee is None or str(employee.get("tool_policy") or "").strip().lower() != "office":
                return AgentResult(
                    text="当前数字员工没有办公文件处理权限，请切换到表格专员或文稿专员。",
                    mode=Mode.OFFICE, error="employee-permission-denied",
                )
        target = self._pick_file(ctx, text)

        # ---- 无目标文件且用户明显在给文件：先把文件落盘再处理
        if not target and ctx.attachments:
            target = self._pick_file(ctx, text, from_attachments=True)

        # ---- 快路：对单文件做 inspect / preview / count / export pdf
        if target:
            fast = await self._try_fast(ctx, target, text)
            if fast is not None:
                return fast

        # ---- 需要文件却没找到 -> 先问清楚。
        #      拿一句「看看这个表」去问模型，只会得到一句没用的错误，
        #      而且在离线模式下更是自相矛盾。先问，最省事也最准。
        #
        #      这里问的是「用哪个文件」—— 选错了整个任务都白做，
        #      属于**不可逆方向性错误**（用户要重做一遍），
        #      所以是最该出询问卡片的场景之一。
        #      以前只有纯文本，用户得照着文件名手打一遍；
        #      改成卡片后可以直接点。
        if not target and _needs_existing_file(text):
            files = _available_files()
            if files:
                listing = "\n".join(f"  {n}" for n in files)
                # 卡片只是**建议**，文本永远留着。
                # 卡片只在 2~5 个文件时给：少于 2 个不算选择题，
                # 多于 5 个超了选项上限、给 20 个选项等于没给。
                card = None
                if 2 <= len(files) <= MAX_ASK_OPTIONS:
                    card = parse_ask({
                        "question": "要处理哪个文件？",
                        "reason": "你说要处理表格，但没说是哪一个。"
                                  "选错了这一轮就得重做。",
                        "options": [{"text": n} for n in files],
                        "suggest": f"我按修改时间排的序，最可能是「{files[0]}」。"
                                   f"不对就点别的，或者把文件名直接告诉我。",
                    }, ctx.msg.session_key, operation_id=ctx.msg.id,
                       employee_id=str(getattr(ctx, "employee_id", "") or "").strip())
                return AgentResult(
                    text="要处理哪个文件？手边有这些：\n\n"
                         + listing
                         + "\n\n点一个就行，或者直接把文件发给我。",
                    mode=Mode.OFFICE,
                    asks=[card] if card is not None else [],
                )
            return AgentResult(
                text="要处理哪个文件？\n\n"
                     "把文件发给我，或者放到 data/inbox/ 之后告诉我文件名。",
                mode=Mode.OFFICE,
            )

        # ---- 常规路：交给 AI 规划
        context = runner.workspace_context()
        if target:
            context = f"  - 用户当前指向：{target}\n" + context

        plan = await runner.plan(
            text, list(ctx.session.history), context,
            uid=ctx.uid, employee_id=employee_id,
        )

        if plan.error:
            return AgentResult(text=plan.error, mode=Mode.OFFICE, error=plan.error)

        if plan.need_input and not plan.ops:
            return AgentResult(text=plan.need_input, mode=Mode.OFFICE)

        if not plan.ops:
            return AgentResult(
                text="没能提取出具体操作。说得再具体一点，例如：\n\n"
                     "  ▸ 把销售表按地区汇总\n"
                     "  ▸ 给这个表去重\n"
                     "  ▸ 根据这个大纲做一份 PPT",
                mode=Mode.OFFICE,
            )

        log.info("办公计划：%s | %d 步", plan.summary, len(plan.ops))

        results = await runner.execute(plan.ops)

        ok, message = await runner.verify(
            text, results, uid=ctx.uid, employee_id=employee_id,
        )

        # ---- 收集产出文件
        files: list[str] = []
        for _op, res in results:
            for f in res.files:
                if f not in files:
                    files.append(f)
        # 只回传本次新生成的文件，避免把用户原文件重复发回去
        new_files = [f for f in files if _is_fresh(f)]

        ctx.session.last_files = files[:5]
        if files:
            ctx.session.context_file = files[-1]

        body = message or "已完成。"
        text_out = notice("这次没有全部做成") + "\n" + body if not ok else body

        if new_files:
            names = "   ".join(Path(f).name for f in new_files[:5])
            text_out += f"\n\n产出文件  {names}"

        return AgentResult(
            text=text_out,
            files=new_files[:8],
            mode=Mode.OFFICE,
            error="" if ok else "verify-failed",
        )

    # -------------------------------------------------------------- 目标文件

    def _pick_file(self, ctx: ModeContext, text: str, *, from_attachments: bool = False) -> str:
        """找出这次操作针对哪个文件。"""
        # 1) 本轮附件
        pool = ctx.attachments or ctx.msg.attachments
        for att in pool:
            if Path(att.path).suffix.lower() in _SUFFIX_KIND:
                return att.path

        # 2) 文本里直接写了文件名
        # >> 不能把动词和空格吞进路径 <<
        # 原来写的是 `[\w\u4e00-\u9fff /\\-]+\.(xlsx|…)`，字符集里带空格，
        # 于是「把 数据/工作区/验证.xlsx 导出成 PDF」整段被当成文件名，
        # 报「找不到文件『把 数据/工作区/验证.xlsx』」。
        # 现在两条：带引号的整段；不带引号的**不允许空格**。
        m = re.search(
            r'"([^"\n]+?\.(?:xlsx|xlsm|xls|csv|pptx|ppt))"'
            r"|([^\s，。；、,;\"']+?\.(?:xlsx|xlsm|xls|csv|pptx|ppt))",
            text, re.I,
        )
        if m:
            candidate = (m.group(1) or m.group(2) or "").strip()
            try:
                return str(excel_ops.resolve_path(candidate))
            except FileNotFoundError:
                return candidate

        # 3) 指代词 -> 用会话上下文
        if re.search(r"(这个表|那个表|这张表|刚才那个|这个文件|它|这个ppt|这个文档)", text, re.I):
            if ctx.session.context_file:
                return ctx.session.context_file
            if ctx.session.last_files:
                return ctx.session.last_files[-1]

        return ""

    # -------------------------------------------------------------- 快路

    async def _try_fast(self, ctx: ModeContext, target: str, text: str) -> AgentResult | None:
        """短指令直达。返回 None 表示「这不是快路能办的」，交给 AI 规划。

        >> 所有文件操作都必须丢线程池 <<
        这些函数是同步阻塞的（读盘、解析 XML、压缩写盘），直接在事件循环里跑
        会把整个 Agent 冻住 —— 期间收不到任何消息，控制台看起来就是「卡死」。
        这是踩过的真实缺陷：早期版本「看看这个表」在一个没有 <dimension>
        的文件上会同步扫全表 13 秒，那 13 秒里整个程序是死的。
        """
        kind = _SUFFIX_KIND.get(Path(target).suffix.lower())
        if kind is None:
            return None

        intent = ""
        for pat, name in _FAST:
            if pat.search(text):
                intent = name
                break
        if not intent:
            return None

        # 只有在「短指令」时才走快路；句子一长说明是复合需求，交给 AI 规划。
        # >> 导出 PDF 例外 <<
        # 「把 xxx 导出成 PDF，放到 数据/回传区」是完整的一句话，长度超过 30，
        # 但它没有任何歧义。为此把它推给模型，模型会去写一段 Python 导出代码，
        # 既慢又容易失败 —— 实测就失败在「模型返回的 JSON 解析不了」。
        # 只要没有「然后/再/顺便」这种复合信号，导出就走本地。
        if intent == "pdf":
            if len(text) > 120 or any(w in text for w in ("然后", "再帮", "并且", "顺便", "同时")):
                return None
        elif intent == "group":
            if kind != "excel" or len(text) > 80:
                return None
            if any(w in text for w in ("然后", "再帮", "并且", "顺便", "同时")):
                return None
        elif len(text) > 30:
            return None

        out_dir = _pdf_out_dir(text) if intent == "pdf" else ""

        def run() -> "OpResult | None":
            if intent == "inspect":
                return excel_ops.inspect_workbook(target) if kind == "excel" else ppt_ops.inspect_ppt(target)
            if intent == "preview":
                return excel_ops.preview(target) if kind == "excel" else ppt_ops.inspect_ppt(target)
            if intent == "count":
                return excel_ops.count_rows(target) if kind == "excel" else ppt_ops.inspect_ppt(target)
            if intent == "pdf":
                if kind == "ppt":
                    return ppt_ops.export_pdf(target, out_dir)
                if kind == "excel":
                    return excel_ops.export_pdf(target, out_dir)
                return None
            if intent == "group":
                if kind != "excel":
                    return None
                plan = _group_plan(text, excel_ops.sheet_columns(target))
                if plan is None:
                    return None
                index_col, value_cols = plan
                m = _OUTFILE.search(text)
                return excel_ops.pivot_table(
                    file=target, out=(m.group(1) if m else ""),
                    index=[index_col], values=value_cols, aggfunc="sum",
                )
            return None

        try:
            res = await asyncio.to_thread(run)
        except FileNotFoundError as exc:
            return AgentResult(text=str(exc), mode=Mode.OFFICE, error="not-found")

        if res is None:
            return None

        files = [f for f in res.files if _is_fresh(f)]
        ctx.session.context_file = target
        return AgentResult(
            text=res.text,
            files=files,
            mode=Mode.OFFICE,
            error="" if res.ok else "failed",
        )


def _is_fresh(path: str, window: float = 180.0) -> bool:
    """判断文件是不是本次任务新生成的（用于决定要不要回传）。"""
    import time

    try:
        p = Path(path)
        return p.exists() and (time.time() - p.stat().st_mtime) < window
    except OSError:
        return False
