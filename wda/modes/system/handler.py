"""系统控制模式：自然语言 -> 动作 -> 安全闸门 -> 执行。

快慢两条路
----------
- **快路（规则）**：「截图」「电脑状态」这类高频短指令直接命中，0ms 解析，
  连 AI 都不用调。用户等 200ms 和等 2s 的体感差别很大。
- **慢路（AI）**：「把 chrome 关了然后把桌面上那个报告发我」这种复合句交给模型解析。

所有动作都经过 ``SecurityGate``：高危挂起等确认，黑名单直接拒绝。
"""

from __future__ import annotations

import asyncio
import re

from ...ai.client import get_ai
from ...ai.prompts import SYSTEM_INTENT_SYSTEM
from ...logging_setup import get_logger
from ...schemas import AgentResult, Mode, Risk
from ...security import BlockedError, get_gate
from ..base import ModeContext
from .desktop_ops import ACTIONS, OpResult, dispatch, normalize_params

log = get_logger("mode.system")

#: 规则直达表：(正则, 动作, 参数构造)
#: 这里覆盖的是「高频且歧义低」的指令 —— 命中就不用调 AI，
#: 既省一次网络往返，也保证没有 API Key 时这些事照样能干。
_FAST: list[tuple[re.Pattern[str], str, dict]] = [
    (re.compile(r"^\s*(截图|截个屏|截屏|screen\s*shot|拍个屏|看看屏幕)\s*[。.!！]?\s*$", re.I),
     "screenshot", {}),
    (re.compile(r"(电脑状态|系统状态|电脑怎么样|内存|cpu|磁盘|电量|电池|配置|运行多久)", re.I),
     "sys.info", {}),
    (re.compile(r"(进程|占用|谁在吃|卡不卡|好卡|很卡|卡顿|卡死|哪个程序)", re.I),
     "proc.list", {"top": 10}),

    # ---- 命令行：留着「运行/执行/跑」这几种最自然的说法
    (re.compile(r"^\s*(?:运行|执行|跑一下|跑个|执行一下|run)\s*[：:]?\s*(?P<t>.+?)\s*$", re.I),
     "cmd.run", {}),

    # ---- 打开 / 关闭
    (re.compile(r"^\s*(打开|启动|开一下|开个|帮我开)\s*[：:]?\s*(?P<t>[\u4e00-\u9fffA-Za-z0-9_. -]+?)\s*[。.!！]?\s*$", re.I),
     "app.open", {}),
    (re.compile(r"^\s*(关闭|关掉|退出|结束|帮我关)\s*[：:]?\s*(?P<t>[\u4e00-\u9fffA-Za-z0-9_. -]+?)\s*[。.!！]?\s*$", re.I),
     "app.close", {}),

    # ---- 看文件
    (re.compile(r"^\s*(?:查看文件|读一下|看看这个文件|打开文件|cat)\s*[：:]?\s*(?P<t>.+?)\s*$", re.I),
     "fs.read", {}),
    (re.compile(r"^\s*(?:找文件|搜文件|搜索文件|find)\s*[：:]?\s*(?P<t>.+?)\s*$", re.I),
     "fs.find", {}),
    # 「看看桌面上有什么」：只把目录关键词收进 target，
    # 后面的「上有什么」属于语气词，不能一起吞进路径
    (re.compile(
        r"^\s*(?:列出|看看|查看|打开)\s*[：:]?\s*"
        r"(?P<t>(?:桌面|下载文件夹|下载|文档|图片|照片|音乐|视频|D盘|C盘|E盘|d盘|c盘|e盘)文件夹?)\s*"
        r"(?:上|里|中|里面)?\s*(?:有什么|有哪些|的文件|里有什么|东西|文件列表|列表)?\s*[。.!！]?\s*$",
        re.I), "fs.list", {}),
    (re.compile(r"(桌面|下载文件夹|文档|图片|D盘|C盘).{0,6}(有什么|文件|列表|里面|东西)", re.I),
     "fs.list", {}),
]

#: 需要确认的动作的中文说明
_DESC = {
    "app.close": "结束这个程序的进程，未保存的内容会丢失",
    "fs.delete": "删除文件/文件夹",
    "cmd.run": "在这台电脑上执行命令行",
}


class SystemMode:
    name = "system"

    async def handle(self, ctx: ModeContext) -> AgentResult:
        text = ctx.text.strip()
        employee_id = str(getattr(ctx, "employee_id", "") or "").strip()
        if employee_id:
            from ...device_skills import employee_context

            employee = employee_context(employee_id)
            if employee is None or str(employee.get("tool_policy") or "").strip().lower() != "desktop":
                return AgentResult(
                    text="当前数字员工没有桌面控制权限，请切换到桌面操作员。",
                    mode=Mode.SYSTEM, error="employee-permission-denied",
                )
        if not text:
            return AgentResult(text="你想让我做什么？", mode=Mode.SYSTEM)

        action, params, how = await self._parse(text, ctx)
        if not action or action == "unknown":
            return AgentResult(
                text="这句话没能解析成具体操作。换个说法，例如：\n\n"
                     "  ▸ 打开记事本\n"
                     "  ▸ 截个屏\n"
                     "  ▸ 看看桌面上有什么\n"
                     "  ▸ 关掉浏览器",
                mode=Mode.SYSTEM,
            )

        log.info("系统动作 %s(%s) via %s", action, params, how)

        # ---------------- 执行（含安全闸门）
        try:
            return await self._run(ctx, action, params)
        except BlockedError as exc:
            return AgentResult(text=str(exc), mode=Mode.SYSTEM, error="blocked")
        except Exception as exc:  # noqa: BLE001
            log.error("系统动作失败 %s：%s", action, exc, exc_info=True)
            return AgentResult(text=f"操作失败：{exc}", mode=Mode.SYSTEM, error=str(exc))

    # -------------------------------------------------------------- 解析

    async def _parse(self, text: str, ctx: ModeContext | None = None) -> tuple[str, dict, str]:
        # --- 快路
        for pat, action, base_params in _FAST:
            m = pat.search(text)
            if not m:
                continue
            params = dict(base_params)
            target = (m.groupdict() or {}).get("t")
            if target:
                params["target"] = target.strip()
            # 开了/关了 是互斥语义，别被 "打开" 的正则误伤
            if action == "app.close" and "打开" in text:
                continue
            return action, params, "rule"

        # --- 慢路
        ai = get_ai()
        if not ai.endpoint.ready:
            return "unknown", {}, "offline"

        parse_text = text
        # ctx 可能为空（自测直接调 _parse）——上下文文件只是锦上添花
        if ctx is not None and getattr(ctx.session, "context_file", ""):
            parse_text += f"\n（当前上下文文件：{ctx.session.context_file}）"

        try:
            from ...preamble import with_preamble

            data = await ai.chat_json(
                [
                    {
                        # 这条只是把一句话分类成动作，不参与协作：
                        # 板块说明和聊天室说明对它都没用处，
                        # 每句话多那几百 token 是白花。
                        "role": "system", "content": with_preamble(
                            SYSTEM_INTENT_SYSTEM, getattr(ctx, "uid", "me"), text,
                            employee_id=str(getattr(ctx, "employee_id", "") or ""),
                            with_domains=False, with_forum=False),
                    },
                    {"role": "user", "content": parse_text},
                ],
                temperature=0.0,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("系统指令解析失败：%s", exc)
            return "unknown", {}, "ai-error"

        action = str(data.get("action", "unknown"))
        params = data.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        # 只保留动作声明的参数，防止模型塞奇怪的东西进来
        return action, params, "ai"

    # -------------------------------------------------------------- 执行

    async def _run(self, ctx: ModeContext, action: str, params: dict) -> AgentResult:
        gate = get_gate()

        if action not in ACTIONS:
            return AgentResult(
                text=f"不认识的操作「{action}」。", mode=Mode.SYSTEM, error="unknown-action"
            )

        # >> 先归一化参数名，再做任何安全判定。
        #   曾出现过「检查 params['command'] 但执行用 params['target']」，
        #   导致 `format c:` 绕过了主闸门（靠第二层 _DEADLY 才拦住）。
        params = normalize_params(action, params)

        # --- 档案里用户自己写的禁止项（优先级高于内置规则）
        gate.check_profile(ctx.uid, action, params, user_text=ctx.text)

        # --- 黑名单（不给确认机会）
        if action == "cmd.run":
            gate.screen_command(str(params.get("command", "")))
        if action == "fs.delete":
            # 越界会抛 BlockedError
            gate.screen_delete_path(str(params.get("path", "")))

        # --- 高危 -> 挂起等确认
        risk = gate.classify(action, params)
        # 只读命令（ipconfig / dir / git status …）不弹确认，否则太烦且没意义。
        # 但「严格档」的定义就是所有命令都问 —— 这里必须让路，否则被降回 SAFE。
        if (gate.mode != "strict"
                and action == "cmd.run"
                and gate.is_readonly_command(str(params.get("command", "")))):
            risk = Risk.SAFE

        if risk is Risk.HIGH:
            desc = _DESC.get(action, "这个操作有副作用，会影响电脑状态")
            # 目标由 prompt() 自己从 params 里取，这里只传一句话说明
            pending = gate.require_confirm(
                ctx.msg.session_key,
                action,
                params,
                desc,
                employee_id=str(getattr(ctx, "employee_id", "") or "").strip(),
            )
            return AgentResult(text=pending.prompt(), mode=Mode.SYSTEM)

        # --- 执行（阻塞操作丢线程池）
        result: OpResult = await self._dispatch_with_progress(ctx, action, params)
        gate.audit_append(action, params, "done" if result.ok else "fail")

        if not result.ok:
            return AgentResult(text=result.text or "操作没成功。", mode=Mode.SYSTEM, error="failed")

        return AgentResult(
            text=result.text or "完成。",
            files=result.files,
            mode=Mode.SYSTEM,
        )

    # -------------------------------------------------------------- 执行（带进度）

    @staticmethod
    def _target_text(action: str, params: dict) -> str:
        for key in ("command", "path", "target", "app", "name", "program"):
            value = str(params.get(key) or "").strip()
            if value:
                return value[:200]
        return ""

    async def _dispatch_with_progress(self, ctx: ModeContext, action: str, params: dict) -> OpResult:
        """执行动作并把 tool_start / tool_end 推给控制台。

        以前系统模式是「闷头执行」：界面只看到最后一句结果，
        执行详情面板也拿不到任何一步 —— 「后台进程」永远是空的。
        进度走 ctx.on_progress（→ 回执 + WS），失败也发 tool_end，不留悬挂的「执行中」。
        """
        import time
        import uuid

        sink = getattr(ctx, "on_progress", None)
        tool_id = f"sys-{uuid.uuid4().hex[:10]}"
        target = self._target_text(action, params)
        label = _DESC.get(action, action)
        started = time.perf_counter()
        if sink is not None:
            try:
                await sink({
                    "kind": "tool_start",
                    "id": tool_id,
                    "name": action,
                    "label": label,
                    "text": f"{label}：{target}" if target else label,
                })
            except Exception:  # noqa: BLE001
                sink = None
        try:
            result = await asyncio.to_thread(dispatch, action, params)
        except Exception:
            if sink is not None:
                try:
                    await sink({
                        "kind": "tool_end", "id": tool_id, "name": action,
                        "ok": False, "ms": int((time.perf_counter() - started) * 1000),
                        "summary": "执行异常",
                    })
                except Exception:  # noqa: BLE001
                    pass
            raise
        if sink is not None:
            try:
                await sink({
                    "kind": "tool_end", "id": tool_id, "name": action,
                    "ok": bool(result.ok),
                    "ms": int((time.perf_counter() - started) * 1000),
                    "summary": (result.text or "")[:200],
                })
            except Exception:  # noqa: BLE001
                pass
        return result

    # -------------------------------------------------------------- 确认后执行

    async def resume(self, ctx: ModeContext, action: str, params: dict) -> AgentResult:
        """用户确认后真正执行挂起的动作。"""
        employee_id = str(getattr(ctx, "employee_id", "") or "").strip()
        if employee_id:
            from ...device_skills import employee_context

            employee = employee_context(employee_id)
            if employee is None or str(employee.get("tool_policy") or "").strip().lower() != "desktop":
                return AgentResult(
                    text="当前数字员工没有桌面控制权限，已拒绝继续执行。",
                    mode=Mode.SYSTEM, error="employee-permission-denied",
                )
        gate = get_gate()
        log.info("执行已确认的高危动作 %s(%s)", action, params)
        try:
            result: OpResult = await self._dispatch_with_progress(ctx, action, params)
        except BlockedError as exc:
            return AgentResult(text=str(exc), mode=Mode.SYSTEM, error="blocked")
        except Exception as exc:  # noqa: BLE001
            return AgentResult(text=f"执行失败：{exc}", mode=Mode.SYSTEM, error=str(exc))

        gate.audit_append(action, params, "confirmed-done" if result.ok else "confirmed-fail")
        text = result.text or "完成。"
        return AgentResult(
            text="已执行\n\n" + text,
            files=result.files,
            mode=Mode.SYSTEM,
        )
