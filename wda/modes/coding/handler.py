"""代码模式 —— 把 coding 引擎接进 Agent 的主流程。

它是**第一能力**：路由优先判它，因为代码任务的判据最明确
（明确在指文件、明确在说改什么），误判成本也最低。

和办公模式的关键区别：办公是「一次规划、顺序执行」，
代码是「反复来回」—— 看、改、跑、看报错、再改。
所以这里不套 runner，直接用 coding 引擎自己的循环。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path

from ...ai import get_ai
from ...config import ROOT
from ...identity import effective_uid
from ...logging_setup import get_logger
from ...preamble import profile_block
from ...schemas import AgentResult, Mode
from ...spaces import get_spaces
from ..base import ModeContext

log = get_logger("mode.coding")

#: 代码任务的判据。**要保守** —— 宁可漏判（落回普通对话），
#: 也不要误判（把「帮我改个 PPT」当成改代码）。
#: 纯文件系统操作：新建/删除/复制/移动/重命名 + 文件夹(目录)/文件。
#: 这类请求该走 system 模式（它有 make_dir），不是代码任务。
#: 存在的理由见 looks_like_code 里那段注释（实测踩过）。
import re as _re

_FS_OP = _re.compile(
    r"(新建|创建|建个|建一个|建一下|删除|删掉|移除|复制|拷贝|移动|重命名|改名|清空)"
    r"[^，。；]{0,12}?(文件夹|目录|文件)"
)

#: 出现这些词时，上面那条不生效 —— 说明真的在谈代码/文档内容
_FS_NOT_CODE_EXCEPT = (
    "代码", "脚本", "函数", "报错", "bug", "接口", "配置", "代码库", "仓库",
    ".py", ".js", ".ts", ".json", ".yaml", ".yml", ".toml", "内容写", "写入",
)

_CODE_HINTS = (
    "代码", "函数", "方法", "类", "模块", "脚本", "程序", "项目", "代码仓库", "git仓库", "git 仓库",
    "重构", "报错", "异常", "堆栈", "traceback", "bug", "修一下", "跑不起来",
    "编译", "运行不了", "测试", "单测", "单元测试", "pytest", "npm", "git",
    "接口", "api", "路由", "依赖", "导入", "import", "commit", "提交",
    "写个", "实现一个", "加上", "改一下", "优化一下", "性能",
    "缩进", "语法", "变量", "循环", "递归", "正则", "类型",
    "html", "css", "javascript", "typescript", "python", "java", "golang",
    "rust", "sql", "vue", "react", "node",
    # ↓ 2026-10-13 新增：口语化的「在改代码」信号
    "哪里有问题", "哪儿有问题", "什么地方有问题", "有问题的地方", "有问题吗",
    "刚才那个错", "哪个错了", "哪儿错了",
    "逻辑", "逻辑有问题", "逻辑错",
    "没生效", "不生效", "不起作用", "没反应", "不管用", "不灵",
    "为什么不行", "为啥不行", "怎么不行", "不行啊", "不能用", "用不了",
    "接着改", "继续改", "再改改", "再试一次", "还没好", "接着做", "继续做",
    "修复", "修好", "改好", "没搞定", "还是不行", "还不对", "又错",
    "不对", "错了", "有误", "调试", "排查", "定位问题",
    "为什么错", "错在哪", "哪错了", "什么错", "怎么回事",
    "这个功能", "这段逻辑", "这个地方", "这块代码", "这个文件", "这个模块",
    "改好了", "改完", "改了吗", "通了吗", "过没过", "跑过", "能跑了",
    "脚本报错", "启动失败", "装不上", "导不进去", "引不进来",
    # >> 这里原来有一个裸词「文件」<<
    # 它把「新建一个文件夹」「把文件整理一下」这类系统操作全吸进代码任务。
    # 单独的「文件」不是代码信号；能说明是代码的是「这个文件」「配置文件」
    # 「文件里」这类带上下文的说法，下面几条已经覆盖。
    "目录结构", "配置文件", "依赖装不上",
    "写代码", "改代码", "看代码", "读一下代码", "检查代码", "审一下",
)

#: 出现这些词就**肯定不是**代码任务（避免误判把别的事抢过来）。
#:
#: >> 2026-10-13 修正 <<
#: 原来里面有「桌面」「截图」「进程」三个词，造成严重误伤：
#: 用户说「这个按钮在**桌面**上点不动」「运行**进程**时报错」，
#: 会因为这些词被踢出代码模式 —— 而这**恰恰是最需要改代码的时候**。
#:
#: 规则：**只有当句子里没有任何代码信号时，这些词才排除它。**
#: 有代码信号就照常进 coding（两段式判据见 looks_like_code）。
_NOT_CODE = (
    "ppt", "幻灯片", "演示文稿", "汇报", "excel", "表格", "透视", "去重",
    "截个屏", "截屏", "截图",
    "关机", "心情", "难过", "累", "开心",
)

#: 文件后缀 -> 说明这是在指代码文件
_CODE_SUFFIX = (
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".rb", ".php",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".swift", ".kt", ".sh", ".ps1",
    ".vue", ".svelte", ".sql", ".toml", ".cfg", ".ini",
)


def looks_like_code(text: str) -> bool:
    """本地判据。**不用模型** —— 快、免费、离线可用。

    两段式（2026-10-13 改）
    ----------------------
    原来是「先看排除词否决，再看代码词命中」。这个顺序有问题：

    >>> 踩过的坑 <<
    用户说「这个按钮在**桌面**上点不动」——命中排除词「桌面」，
    被一票否决，落到普通对话。而这**恰恰是最需要改代码的时候**。

    现在改成：
      1. 有**强**代码信号（.py/.tsx/traceback 这类）→ 直接进，不管排除词
      2. 有**弱**代码信号（口语化的「没生效」「接着改」）→ 只要有排除词就否决
      3. 否则落普通对话

    为什么分强弱：`.py` 结尾不可能是在聊 PPT；
    而「修复」这种词两边都可能用（修 bug / 修复照片），不能压倒排除词。
    """
    t = (text or "").lower()
    if not t.strip():
        return False

    # ---- 强信号：文件后缀。技术上一行就能证明这是代码
    if any(t.strip().endswith(s) for s in _CODE_SUFFIX):
        return True

    # ---- 纯文件系统操作：不是代码任务 <<
    # 实测：「在我电脑桌面上新建一个文件夹，叫AgentTeam测试」
    #   → _CODE_HINTS 里有裸词「文件」，而「文件夹」包含它
    #   → 判成 coding(0.85) → 进代码工具链 → 用户看到它去开 MCP / 扫工作区，
    #     而他想干的事只是建个目录。
    # 「新建 / 删除 / 复制 / 移动 / 重命名 + 文件(夹) / 目录」属于系统操作，
    # 交给 system 模式（它有 make_dir），不该进 coding。
    # 注意：这条放在后缀判据**之后** —— 「新建 a.py」仍然算代码。
    if _FS_OP.search(t) and not any(w in t for w in _FS_NOT_CODE_EXCEPT):
        return False

    has_hint = any(w in t for w in _CODE_HINTS)
    if not has_hint:
        return False

    # ---- 有代码信号了。排除词此时**只当减速带，不当否决权** ——
    # 除非它强到不该讨论代码（比如整句在谈 PPT 排版）。
    strong_not_code = ("ppt", "幻灯片", "演示文稿")
    if any(w in t for w in strong_not_code):
        # 「帮我改代码，导出成 PPT」这种仍应进 —— 所以只在「几乎全是 PPT 词」时否决
        ppt_hits = sum(t.count(w) for w in strong_not_code)
        if ppt_hits >= 2 and not any(
            w in t for w in ("代码", "函数", "报错", "bug", "脚本", "项目", "重构")
        ):
            return False
    return True


class CodingMode:
    name = "coding"

    def __init__(self) -> None:
        self._engines: dict[str, object] = {}

    async def handle(self, ctx: ModeContext) -> AgentResult:
        from dataclasses import replace
        from ...coding import CodingEngine
        from ...config import get_config

        text = ctx.text.strip()
        uid = effective_uid(ctx.msg.sender)
        employee_id = str(getattr(ctx, "employee_id", "") or "").strip()
        if employee_id:
            from ...device_skills import employee_context

            employee = employee_context(employee_id)
            if employee is None or str(employee.get("tool_policy") or "").strip().lower() != "coding":
                return AgentResult(
                    text="当前数字员工没有代码工程权限，请切换到代码工程师。",
                    mode=Mode.CODING, error="employee-permission-denied",
                )
        cfg = getattr(ctx, "cfg", None) or get_config()
        local = _task_command(text)
        resume = _resume_command(text)
        direct = None if resume is not None else _version_command(text)
        auth_session_key = getattr(ctx.msg, "session_key", "") or ""
        session_key = auth_session_key or f"{getattr(ctx.msg, 'channel', 'coding')}:{getattr(ctx.msg, 'sender', uid)}"
        root_ctx = ctx
        if local is not None:
            op, path = local
            if path:
                root_ctx = replace(ctx, text=f'"{path}"')
            root = await asyncio.to_thread(self._pick_root, root_ctx, uid, allow_spaces=False)
            if root is None:
                return AgentResult(text="请明确代码项目的绝对路径，或先选择当前会话的代码工作区。",
                                   mode=Mode.CODING, error="coding-workspace-required")
            return await self._local_task(session_key, root, op, employee_id)

        old = self._engines.get(session_key)
        if old is not None and getattr(old[0], "_driving", False):
            return AgentResult(text="代码任务正在执行，不能重复发起或续跑。",
                               mode=Mode.CODING, error="coding-busy")
        if direct is not None:
            path, call = direct
            if isinstance(call, str):
                return AgentResult(text=call, mode=Mode.CODING, error="coding-version-command-invalid")
            if path:
                root_ctx = replace(ctx, text=f'"{path}"')
        elif resume:
            root_ctx = replace(ctx, text=f'"{resume}"')

        root = await asyncio.to_thread(self._pick_root, root_ctx, uid)
        if root is None:
            return AgentResult(text="未选择代码工作区。请先指定项目的绝对路径或切换到项目空间；不会使用 Agent 当前目录。",
                               mode=Mode.CODING, error="coding-workspace-required")
        if direct is None or call.tool == "restore":
            ctx.session.context_file = str(root)
        if old is not None:
            if (resume is not None and getattr(old[0], "employee_id", "") != employee_id):
                return AgentResult(text="当前数字员工与内存中的代码任务身份不匹配，已拒绝续跑。",
                                   mode=Mode.CODING, error="coding-employee-mismatch")
            # 恢复/直接版本操作只释放内存栈，不写盘；恢复失败时必须保留原检查点。
            if resume is not None or direct is not None:
                await self._cleanup_entry(session_key, old)
            else:
                await self._discard_entry(session_key, old)
        log.info("代码任务：root=%s  effort=%s", root, cfg.coding.effort)
        profile = "" if direct is not None else await asyncio.to_thread(profile_block, uid)
        if employee_id:
            from ...preamble import employee_block

            staff = await asyncio.to_thread(employee_block, employee_id, text)
            if staff:
                profile = (profile + "\n\n" + staff) if profile else staff
        operation_id = str(getattr(ctx, "operation_id", "") or "").strip() or uuid.uuid4().hex
        # 子任务声明了工作目录时，目录就是边界，不是建议。
        confine_root = ""
        if str(getattr(ctx, "task_id", "") or "").strip():
            candidate = str(getattr(ctx.session, "context_file", "") or "").strip()
            if candidate:
                from pathlib import Path as _Path

                p = _Path(candidate)
                if p.is_absolute() and p.is_dir():
                    confine_root = str(p.resolve())
        executor = await asyncio.to_thread(self._make_executor, ctx, auth_session_key, operation_id)
        authorize = await asyncio.to_thread(self._make_authorizer, ctx, auth_session_key, operation_id)
        ai = None if direct is not None else await asyncio.to_thread(get_ai)
        def on_step(message: str) -> None:
            callback = getattr(ctx, "on_step", None)
            if callback is not None:
                callback(message)
        engine = await asyncio.to_thread(
            CodingEngine, root,
            ai=ai,
            executor=executor,
            authorize=authorize,
            profile=profile,
            effort=cfg.coding.effort,
            max_file_reads=cfg.coding.max_file_reads,
            verify_timeout=cfg.coding.verify_timeout,
            on_step=on_step,
            on_progress=getattr(ctx, "on_progress", None),
            owner="" if direct is not None else session_key,
            employee_id=employee_id,
            task_id=str(getattr(ctx, "task_id", "") or "").strip(),
            operation_id=operation_id,
            confine_root=confine_root,
        )

        entry = (engine, operation_id)
        self._engines[session_key] = entry
        try:
            if resume is not None:
                res = await engine.resume_saved()
            else:
                res = (await engine.run_tool(call) if direct is not None
                       else await engine.run(text, list(ctx.session.history)))
        except asyncio.CancelledError:
            message = await self._interrupted_message(engine)
            await self._cleanup_entry(session_key, entry)
            return AgentResult(text=message, mode=Mode.CODING, error="coding-cancelled")
        except Exception as exc:
            await self._cleanup_entry(session_key, entry)
            if resume is not None:
                return AgentResult(text=f"恢复代码任务失败：{exc}；接线层未改写检查点。",
                                   mode=Mode.CODING, error="coding-resume-error")
            raise
        except BaseException:
            await self._cleanup_entry(session_key, entry)
            raise

        if getattr(res, "pending", None) is not None:
            return AgentResult(text=res.render(), mode=Mode.CODING, error="coding-confirmation-required")
        await self._cleanup_entry(session_key, entry)
        return AgentResult(
            text=res.render(),
            mode=Mode.CODING,
            error="" if res.ok else "coding-not-done",
        )

    async def cancel(self, session_key: str, *, preserve_checkpoint: bool = False,
                     reason: str = "") -> None:
        entry = self._engines.get(session_key)
        if entry is not None:
            await self._discard_entry(session_key, entry,
                                      preserve_checkpoint=preserve_checkpoint,
                                      reason=reason)
        else:
            from ...security import get_gate
            get_gate().clear_coding(session_key)

    async def clear_checkpoint(self, session_key: str, root: str | Path) -> bool:
        """删除无内存引擎时遗留的、只属于该会话的检查点。"""
        from ...coding.checkpoint import CheckpointStore
        from ...coding.workspace import Workspace

        candidate = Path(root).expanduser()
        if not candidate.is_absolute() or not candidate.is_dir():
            return False
        store = CheckpointStore(Workspace(candidate), session_key)
        return await asyncio.to_thread(store.delete)

    async def abandon(self, session_key: str) -> None:
        """明确放弃当前任务，并保留不可恢复的审计终态。"""
        await self.cancel(session_key, reason="abandoned")

    async def _local_task(self, session_key: str, root: Path, op: str,
                          employee_id: str = "") -> AgentResult:
        from ...coding.engine import CodingEngine
        from ...coding.checkpoint import CheckpointStore
        from ...coding.workspace import Workspace
        from ...textfmt import kv_block
        store = CheckpointStore(Workspace(root), session_key)
        try:
            state = await asyncio.to_thread(store.load)
            if state is not None:
                validator = CodingEngine(root, ai=None, owner=session_key,
                                         employee_id=employee_id)
                state = validator.validate_checkpoint_state(state)
        except (ValueError, OSError) as exc:
            return AgentResult(text=f"读取代码任务检查点失败：{exc}；未改写检查点。",
                               mode=Mode.CODING, error="coding-checkpoint-error")
        entry = self._engines.get(session_key)
        same_workspace = entry is not None and entry[0].ws.root == root
        if op == "放弃":
            if same_workspace and getattr(entry[0], "_driving", False):
                return AgentResult(text="代码任务正在执行，请先打断再放弃。",
                                   mode=Mode.CODING, error="coding-busy")
            if state is not None:
                import time
                state = dict(state, status="cancelled", reason="abandoned", updated_at=time.time())
                try:
                    await asyncio.to_thread(store.save, state)
                except (ValueError, OSError) as exc:
                    return AgentResult(text=f"放弃代码任务失败：{exc}。",
                                       mode=Mode.CODING, error="coding-checkpoint-error")
            if same_workspace:
                await self._cleanup_entry(session_key, entry)
            return AgentResult(text="已放弃代码任务，不能继续；此前已完成的改动不会自动撤销。"
                               if state is not None or same_workspace else "当前工作区没有代码任务检查点。",
                               mode=Mode.CODING)
        if state is None:
            return AgentResult(text="当前会话在该工作区没有代码任务检查点。", mode=Mode.CODING)
        return AgentResult(text="代码任务状态\n" + kv_block([
            ("工作区", root), ("原任务", state.get("task", "—")),
            ("status", state.get("status", "—")), ("阶段", state.get("phase", "—")),
            ("累计轮", state.get("turns", 0)), ("验证", state.get("verify_status", "not_run")),
            ("文件", "、".join(state.get("touched", [])) or "无"),
        ]), mode=Mode.CODING)

    async def _interrupted_message(self, engine) -> str:
        if engine.checkpoints is None:
            return "已打断。本次直接版本操作不保存任务检查点。"
        if not getattr(engine, "_checkpoint_error", ""):
            try:
                state = await engine.load_checkpoint()
                if (state and state.get("task") == engine.task
                        and state.get("status") in {"active", "paused", "interrupted", "failed"}):
                    if state.get("uncertain_execution"):
                        return "已打断。已保存的检查点记录执行结果不确定，须人工核实，不能自动重放。"
                    return "已打断。已有任务检查点可用；回复“代码继续”可从已保存的安全位置恢复。"
            except (ValueError, OSError):
                pass
        return "已打断。未能确认可用的任务检查点，请检查项目和保存错误后再决定是否恢复。"

    async def _cleanup_entry(self, session_key: str, entry) -> None:
        """生命周期收尾只释放，不重写引擎已经保存的状态。"""
        engine, operation_id = entry
        try:
            await engine.release()
        finally:
            if self._engines.get(session_key) is entry:
                self._engines.pop(session_key, None)
            from ...security import get_gate
            get_gate().clear_coding(session_key, operation_id)

    async def _discard_entry(self, session_key: str, entry, *,
                             preserve_checkpoint: bool = False,
                             reason: str = "") -> None:
        engine, operation_id = entry
        self._engines.pop(session_key, None)
        discard = getattr(engine, "discard", None)
        try:
            if discard is not None:
                await discard(preserve_checkpoint=preserve_checkpoint, reason=reason)
        finally:
            from ...security import get_gate
            gate = get_gate()
            clear = getattr(gate, "clear_coding", None)
            if clear is not None:
                clear(session_key, operation_id)

    async def resume(self, ctx: ModeContext, pending) -> AgentResult:
        employee_id = str(getattr(ctx, "employee_id", "") or "").strip()
        if employee_id:
            from ...device_skills import employee_context

            employee = employee_context(employee_id)
            if employee is None or str(employee.get("tool_policy") or "").strip().lower() != "coding":
                return AgentResult(
                    text="当前数字员工没有代码工程权限，已拒绝继续执行。",
                    mode=Mode.CODING, error="employee-permission-denied",
                )
        session_key = getattr(ctx.msg, "session_key", "")
        if not session_key:
            session_key = f"{getattr(ctx.msg, 'channel', 'coding')}:{getattr(ctx.msg, 'sender', ctx.uid)}"
        entry = self._engines.get(session_key)
        if entry is None:
            return AgentResult(text="代码任务已过期，请重新发起。", mode=Mode.CODING, error="coding-expired")
        engine, operation_id = entry
        if getattr(engine, "_driving", False):
            return AgentResult(text="代码任务正在执行，不能重复续跑。", mode=Mode.CODING, error="coding-busy")
        if (getattr(pending, "operation_id", "") != operation_id or pending.expired
                or engine.pending is not pending):
            await self._cleanup_entry(session_key, entry)
            return AgentResult(text="确认任务已变化或过期，请重新发起。", mode=Mode.CODING, error="coding-expired")
        try:
            result = await engine.resume_confirmed()
        except asyncio.CancelledError:
            message = await self._interrupted_message(engine)
            await self._cleanup_entry(session_key, entry)
            return AgentResult(text=message, mode=Mode.CODING, error="coding-cancelled")
        except BaseException:
            await self._cleanup_entry(session_key, entry)
            raise
        if getattr(result, "pending", None) is None:
            await self._cleanup_entry(session_key, entry)
        return AgentResult(
            text=result.render(), mode=Mode.CODING,
            error=("coding-confirmation-required" if getattr(result, "pending", None) is not None
                   else ("" if result.ok else "coding-not-done")),
        )

    # ---------------------------------------------------------- 工作目录

    def _pick_root(self, ctx: ModeContext, uid: str, *, allow_spaces: bool = True) -> Path | None:
        """从上下文里推断要改哪个项目。

        线索优先级：明确绝对路径 → 上下文文件 → 当前项目空间
        → **项目自己**（`ROOT`）。

        >> 2026-10-13 加的最后一档 <<
        用户反馈：「访问权限到现在没加上」。

        真因不是权限被拦，是**根本选不出项目** ——
        原来四档线索全落空就返回 None，界面上显示
        「未选择代码工作区。请先指定项目的绝对路径」。
        用户看到的就是「没权限」。

        而这个 Agent **就是** `wechat-desktop-agent` 这个项目做的，
        用户说「改一下这个项目」时指的几乎一定是它。
        最后一档直接用 ROOT，省掉「先告诉我项目在哪」这一步。

        为什么原来要留 None 而不是自动用 cwd：
        **绝对不能用 cwd** —— Agent 可能被从任意目录启动，
        猜错就会去改一个毫不相关的项目。
        但 `ROOT`（程序自己的位置）是**确定的**，
        猜错的概率是零。这两者的安全性完全不同。
        """
        import re
        explicit = re.findall(r'"([^"\n]+)"|([A-Za-z]:[/\\][^\s，。；]+)', ctx.text)
        for quoted, plain in explicit:
            p = Path(quoted or plain)
            if p.is_absolute():
                if not p.exists():
                    # >> 目录还不存在，不等于拒绝 <<
                    # 最常见的真实场景就是「在 D:\x 里建个东西」——
                    # 那地方本来就不存在。要求它先存在，等于让用户
                    # 手动建好目录再来提需求，很荒唐。
                    # 判据不该是「在不在」，而是**能不能在它下面建**：
                    # 找最近的已存在祖先，过一遍写入白名单。
                    from ...security import BlockedError, get_gate

                    probe = p
                    while not probe.exists() and probe != probe.parent:
                        probe = probe.parent
                    if not probe.exists():
                        return None
                    try:
                        get_gate().screen_write_path(str(probe))
                    except BlockedError:
                        log.info("指定路径 %s 不存在，且上级 %s 不可写", p, probe)
                        return None
                    log.info("指定路径 %s 还不存在，按上级 %s 建", p, probe)
                    return probe
                return p.resolve() if p.is_dir() else p.resolve().parent
        st = ctx.session
        for cand in (getattr(st, "context_file", ""), *(getattr(st, "last_files", []) or [])):
            if not cand:
                continue
            p = Path(cand)
            if p.is_absolute() and p.exists():
                return p.resolve() if p.is_dir() else p.resolve().parent

        if not allow_spaces:
            return None

        # ---- 项目自己：优先于空间 ----
        # >> 顺序调过来了，这是真 bug <<
        # 原来空间在前。用户只要在空间里放过文件
        # （本项目默认空间就有个 演示_销售数据.xlsx），
        # 空间档就永远命中，「改这个项目」于是**去改一个 xlsx**。
        #
        # 为什么不把空间放前面：空间是「文件存放处」，
        # 而用户说「改这个项目」指的是**代码项目**。
        # 两者混为一谈，就会出现「你让我改代码，它去改了表格」。
        cfg_root = ""
        try:
            from ...config import get_config

            cfg_root = (get_config().coding.project_root or "").strip()
        except Exception:  # noqa: BLE001
            cfg_root = ""
        if cfg_root:
            p = Path(cfg_root).expanduser()
            if p.is_dir():
                return p.resolve()
        if ROOT.is_dir():
            return ROOT.resolve()

        # ---- 空间：项目自己不可用时才退到这里 ----
        spaces = get_spaces()
        active = spaces.dir(spaces.active_slug(uid))
        if active.is_dir() and any(active.iterdir()):
            return active.resolve()
        return None

    # ---------------------------------------------------------- 执行器

    def _make_executor(self, ctx: ModeContext, session_key: str = "", operation_id: str = ""):
        """给引擎一个「跑命令」的能力 —— **必须走安全闸门**。

        引擎自己不做风险判定，它只管调；允不允许在这道闸门里定。
        这样代码模式和系统模式用的是同一套规则，不会出现
        「在聊天里跑 shutdown 要确认，在代码模式里不用」这种漏洞。
        """
        from ...security import BlockedError, get_gate
        from ...config import get_config

        gate = get_gate()
        uid = effective_uid(ctx.msg.sender)
        employee_id = str(getattr(ctx, "employee_id", "") or "").strip()
        cfg = getattr(ctx, "cfg", None) or get_config()

        def exec_cmd(command: str, cwd: str) -> tuple[int, str]:
            from ..system import desktop_ops
            params = {"command": command, "cwd": cwd,
                      "timeout": cfg.coding.verify_timeout}
            try:
                workdir = Path(cwd).expanduser()
                if not workdir.is_absolute() or not workdir.is_dir():
                    return 125, "拒绝执行：cwd 必须是存在的项目绝对目录"
                # >> 这里原来只检查「是不是绝对目录」，没检查「在不在项目里」<<
                # 2026-10-13 之前 cmd.run 每次都要二次确认，所以这里松一点没关系；
                # 现在用户明确要求「命令别每次问」，authorize 直接放行 ——
                # 而 cwd 检查只管「合法路径」，`D:\Windows\System32` 也是合法绝对路径。
                #
                # 后果：AI 可以在**任意目录**跑命令、读别人的文件。
                # 那道唯一剩下的锁就是 cwd，所以它必须是「在目标项目内」，
                # 而不只是「存在」。
                #
                # 判据：cwd 必须落在**当前选定的代码项目**内。
                root = getattr(ctx, "cfg", None)
                proj = _project_root_of(ctx)
                if proj is not None:
                    try:
                        workdir.resolve().relative_to(proj.resolve())
                    except ValueError:
                        return 125, (
                            "拒绝执行：只能在当前代码项目内运行命令。\n"
                            f"项目：{proj}\n"
                            f"命令的目录：{workdir}\n"
                            "（它跑到项目外面去了 —— 那就不是在改这个项目了）")
                gate.screen_command(command)
                marker = getattr(exec_cmd, "_coding_authorized_call", None)
                if marker != ("_coding_authorized_call", command, cwd):
                    kwargs = {"session_key": session_key}
                    import inspect
                    parameters = inspect.signature(gate.authorize_coding).parameters
                    if "operation_id" in parameters:
                        kwargs["operation_id"] = operation_id
                    if ("employee_id" in parameters or any(
                            p.kind is inspect.Parameter.VAR_KEYWORD
                            for p in parameters.values())):
                        kwargs["employee_id"] = employee_id
                    gate.authorize_coding(uid, "cmd.run", params, ctx.text, **kwargs)
            except BlockedError as exc:
                return 125, str(exc)
            res = desktop_ops.run_command(**params)
            return _command_result(res)

        return exec_cmd

    def _make_authorizer(self, ctx: ModeContext, session_key: str = "", operation_id: str = ""):
        from ...security import get_gate
        gate = get_gate()
        uid = effective_uid(ctx.msg.sender)
        employee_id = str(getattr(ctx, "employee_id", "") or "").strip()
        def authorize(action: str, params: dict) -> None:
            kwargs = {"session_key": session_key}
            import inspect
            parameters = inspect.signature(gate.authorize_coding).parameters
            if "operation_id" in parameters:
                kwargs["operation_id"] = operation_id
            if ("employee_id" in parameters or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD
                    for p in parameters.values())):
                kwargs["employee_id"] = employee_id
            gate.authorize_coding(uid, action, params, ctx.text, **kwargs)
        return authorize


def _workspace_command(text: str, command: str) -> str | None:
    """完整命令可前置或后置绝对路径，不把普通聊天当接续。"""
    match = re.fullmatch(
        rf"(?:(?P<before>.+?)\s+)?(?:{command})(?:\s+(?P<after>.+))?",
        (text or "").strip(), re.IGNORECASE,
    )
    if match is None or (match.group("before") and match.group("after")):
        return None
    path = (match.group("before") or match.group("after") or "").strip()
    if not path:
        return ""
    if len(path) >= 2 and (path[0], path[-1]) in {('"', '"'), ("'", "'"), ("“", "”")}:
        path = path[1:-1]
    return path if Path(path).is_absolute() else None


def _resume_command(text: str) -> str | None:
    return _workspace_command(text, r"代码\s*继续|代码\s*恢复任务|继续上次代码任务|恢复代码任务|恢复任务")


def _task_command(text: str) -> tuple[str, str] | None:
    for op, command in (("状态", r"代码\s*任务状态"), ("放弃", r"代码\s*放弃")):
        path = _workspace_command(text, command)
        if path is not None:
            return op, path
    return None


def _version_command(text: str):
    """只接受完整版本指令；路径交回原工作区选择器。"""
    from ...coding.tools import ToolCall

    match = re.fullmatch(
        r'(?:(?P<path>.+?)\s+)?代码\s*(?P<op>历史|diff|恢复|撤销)(?P<args>(?:\s+.*)?)',
        text, re.IGNORECASE,
    )
    if match is None:
        return None
    path = (match.group("path") or "").strip()
    if len(path) >= 2 and (path[0], path[-1]) in {('"', '"'), ("'", "'"), ("“", "”")}:
        path = path[1:-1]
    op = match.group("op").lower()
    args = match.group("args").split()
    valid = all(re.fullmatch(r"v\d{6}", arg) for arg in args)
    if not valid or (op == "历史" and args) or (op == "diff" and len(args) > 2) or (
            op in {"恢复", "撤销"} and len(args) != 1):
        return path, "版本指令格式：代码历史；代码 diff [v000001 [v000002]]；代码恢复 v000001；代码撤销 v000001。"
    if op == "历史":
        return path, ToolCall("history", {})
    if op == "diff":
        return path, ToolCall("diff", dict(zip(("version", "other"), args)))
    return path, ToolCall("restore", {"version": args[0], "side": "before" if op == "撤销" else "after"})


def _project_root_of(ctx) -> Path | None:
    """这个会话当前选定的代码项目根。拿不到就返回 None（不拦）。

    为什么允许 None：不是所有入口都能拿到项目根（比如从微信直接发一句话）。
    拿不到时**不拦**是刻意的 —— 那条路上还有 `authorize_coding`
    和命令黑名单兜着；而如果在这里硬拦，用户会遇到「AI 说要跑命令但说不出为什么」，
    那比放行更难排查。

    但只要**能拿到**，就必须严格：那是唯一剩下的锁。
    """
    st = getattr(ctx, "session", None)
    cf = getattr(st, "context_file", "") if st else ""
    if cf:
        try:
            p = Path(cf)
            if p.is_absolute():
                return p.resolve() if p.is_dir() else p.resolve().parent
        except (OSError, ValueError):
            return None
    return None


def _command_result(res) -> tuple[int, str]:
    """从执行器结果里取退出码和输出。

    >> 类型防护不是洁癖，是这里真的会崩 <<
    原来写 `text = res.text or ""`。MagicMock 是**真值**，
    `or` 根本不会兜住它，于是 MagicMock 进了 `re.match` → TypeError，
    整个 coding 流程直接崩在那儿。
    而 res 来自执行器（可能有 bug、可能是替身、可能字段缺失），
    **属于不可信输入**。一个 TypeError 会把「取退出码」变成「流程挂掉」。
    """
    import re

    text = getattr(res, "text", "")
    # 双重保险：既挡 None/空，也挡 MagicMock 这种「是对象但不是文本」的
    if not isinstance(text, str):
        text = str(text) if text is not None else ""

    data = getattr(res, "data", None)
    if not isinstance(data, dict):
        data = {}
    rc = data.get("returncode")
    # 只认真正的 int（bool 是 int 的子类，那个要挡掉）
    if type(rc) is not int:
        match = re.match(r"^退出码\s+(-?\d+)(?:\s|$)", text)
        if match is None:
            return 125, "命令未完成：无法取得有效退出码\n" + text
        rc = int(match.group(1))
    ok = getattr(res, "ok", False)
    if rc == 0 and not ok:
        return 125, "命令未完成：执行器报告失败\n" + text
    return rc, text


__all__ = ["CodingMode", "looks_like_code"]
