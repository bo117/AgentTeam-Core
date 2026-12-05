"""员工管理工具 —— 主 Agent 管人的那只手。

用户 2026-11-22 的原话：
    「我们有 6 个数字员工。其中一个负责跟你对话，负责和我们对话那个
      有操控其他剩下 5 个 Agent 的所有权限的能力。
      哪怕是装什么 skill、给什么权限都 OK。」

所以这个插件是**给主对话那一路**的。它做四件事：

    staff.list        现在有哪些员工、各自什么岗位、什么权限、挂了哪些技能
    staff.set_skills  改某个员工的技能绑定（相当于替他装/卸 skill）
    staff.set_tools   改某个员工的工具权限组
    staff.enable      启用 / 停用某个员工

>> 为什么子 Agent 拿不到这四个工具 <<
工具权限组是服务端算的（``toolkit._employee_tool_policy``），
而员工管理被**显式排除**在每一个岗位的工具集合之外。
否则一条只读岗位的子任务，可以调 ``staff.set_tools`` 把自己升级成桌面操作 ——
这就是提权，不管提示词里怎么写都拦不住。权限必须靠结构，不靠自觉。

>> 谁能改什么 <<
不能改员工 id、不能改内置标记（``update_employee`` 自己也会拒绝）；
工具权限组只能取 ``device_skills.DEFAULT_TOOL_POLICIES`` 里那五个值，
没有「全部权限」这一档 —— 想放开就明说是哪一组，含糊的「都行」不接受。
每次改动都写一条日志，用户以后问「它什么时候改的」能查得到。
"""

from __future__ import annotations

import asyncio
from typing import Any

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.staff")


class StaffPlugin(Plugin):
    """数字员工的增删改查里，主 Agent 需要的那四个。"""

    slot = "tool"
    name = "员工管理"
    version = "1.0.0"
    description = "查看和调整数字员工的技能、工具权限与启停（仅主对话可用）"

    def tools(self) -> list[dict[str, Any]]:
        return [
            {"name": "staff.list", "label": "看员工名单",
             "desc": "列出所有数字员工：岗位、工具权限组、挂的技能、是否启用。"
                     "改之前先看一眼，不要照记忆猜 id",
             "props": {}, "required": []},
            {"name": "staff.set_skills", "label": "给员工配技能",
             "desc": "把某个员工的技能换成一整套（不是追加）。"
                     "skill_ids 要写真实存在的技能 id；传空数组表示全卸掉",
             "props": {
                 "employee_id": {"type": "string", "description": "员工 id"},
                 "skill_ids": {"type": "array", "items": {"type": "string"},
                               "description": "技能 id 列表"},
             },
             "required": ["employee_id", "skill_ids"]},
            {"name": "staff.set_tools", "label": "给员工换权限组",
             "desc": "只能在这五组里选：coding / desktop / office / skills / command。"
                     "**没有「全部」这一档**；放宽权限前先把代价告诉用户",
             "props": {
                 "employee_id": {"type": "string", "description": "员工 id"},
                 "tool_policy": {"type": "string",
                                 "description": "coding / desktop / office / skills / command"},
             },
             "required": ["employee_id", "tool_policy"]},
            {"name": "staff.enable", "label": "启用或停用员工",
             "desc": "停用后这个员工既不接活，也不会出现在板块清单里",
             "props": {
                 "employee_id": {"type": "string", "description": "员工 id"},
                 "enabled": {"type": "boolean", "description": "true 启用 / false 停用"},
             },
             "required": ["employee_id", "enabled"]},
        ]

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        fn = {
            "staff.list": self._list,
            "staff.set_skills": self._set_skills,
            "staff.set_tools": self._set_tools,
            "staff.enable": self._enable,
        }.get(name)
        if not fn:
            return False, f"没有名为 {name} 的员工工具。"
        try:
            return await asyncio.to_thread(fn, args)
        except Exception as exc:  # noqa: BLE001
            log.warning("员工工具 %s 出错：%s", name, type(exc).__name__)
            return False, f"{name} 出错：{type(exc).__name__}。检查 数据/员工/ 下的配置。"

    # ------------------------------------------------------------ 各工具

    def _list(self, args: dict[str, Any]) -> tuple[bool, str]:
        from ..device_skills import employee_snapshot

        snap = employee_snapshot()
        items = (snap or {}).get("items") or []
        if not items:
            return False, "员工清单读不出来（可能是配置坏了）。"
        lines = [f"数字员工：{len(items)} 位"]
        for it in items:
            lines.append(
                f"- {it.get('id')}｜{it.get('name')}｜{it.get('role') or '—'}"
                f"｜权限组 {it.get('tool_policy') or '—'}"
                f"｜{'启用' if it.get('enabled', True) else '已停用'}"
                f"｜技能 {len(it.get('skill_ids') or [])} 个")
        try:
            from ..skills import get_skills

            ids = [s.id for s in get_skills().list()]
            lines.append("可用技能 id：" + "、".join(ids[:60])
                         + ("……" if len(ids) > 60 else ""))
        except Exception as exc:  # noqa: BLE001
            lines.append(f"（技能清单没读出来：{type(exc).__name__}）")
        return True, "\n".join(lines)

    def _set_skills(self, args: dict[str, Any]) -> tuple[bool, str]:
        from ..device_skills import update_employee
        from ..skills import get_skills

        eid = str(args.get("employee_id") or "").strip()
        raw = args.get("skill_ids")
        if not eid:
            return False, "要给哪个员工配技能？先 staff.list 看 id。"
        if not isinstance(raw, list):
            return False, "skill_ids 要是数组（空数组表示全卸掉）。"
        ids = [str(x).strip().lstrip("@") for x in raw if str(x).strip()]
        known = {s.id for s in get_skills().list()}
        unknown = [x for x in ids if x not in known]
        if unknown:
            return False, ("这些技能 id 不存在，没有替你猜：" + "、".join(unknown[:8])
                           + "。先核对，再重来。")
        res = update_employee(eid, {"skill_ids": ids})
        if not res.get("ok"):
            return False, f"没改成：{res.get('detail') or res.get('error') or res}"
        emp = res.get("employee") or {}
        log.info("主 Agent 改了员工技能：%s → %s", eid, ids)
        return True, (f"已把 {emp.get('name') or eid} 的技能换成："
                      + ("、".join(ids) if ids else "（全部卸掉）")
                      + "。下一轮派活时生效。")

    def _set_tools(self, args: dict[str, Any]) -> tuple[bool, str]:
        from ..device_skills import DEFAULT_TOOL_POLICIES, update_employee

        eid = str(args.get("employee_id") or "").strip()
        policy = str(args.get("tool_policy") or "").strip().lower()
        if not eid:
            return False, "要给哪个员工换权限？先 staff.list 看 id。"
        if policy not in DEFAULT_TOOL_POLICIES:
            return False, ("权限组只能是："
                           + "、".join(sorted(DEFAULT_TOOL_POLICIES))
                           + "。没有「全部」这一档。")
        res = update_employee(eid, {"tool_policy": policy})
        if not res.get("ok"):
            return False, f"没改成：{res.get('detail') or res.get('error') or res}"
        emp = res.get("employee") or {}
        log.info("主 Agent 改了员工权限：%s → %s", eid, policy)
        return True, (f"已把 {emp.get('name') or eid} 的权限组换成 {policy}。"
                      "下一次派活时按新权限过滤工具；已经跑完的活不受影响。")

    def _enable(self, args: dict[str, Any]) -> tuple[bool, str]:
        from ..device_skills import set_employee_enabled

        eid = str(args.get("employee_id") or "").strip()
        enabled = args.get("enabled")
        if not eid:
            return False, "要启用/停用哪个员工？先 staff.list 看 id。"
        if not isinstance(enabled, bool):
            return False, "enabled 要传 true 或 false。"
        res = set_employee_enabled(eid, enabled)
        if not res.get("ok"):
            return False, f"没改成：{res.get('detail') or res.get('error') or res}"
        emp = res.get("employee") or {}
        log.info("主 Agent %s 员工：%s", "启用" if enabled else "停用", eid)
        return True, (f"{emp.get('name') or eid} 已{'启用' if enabled else '停用'}。"
                      + ("" if enabled else "它负责的板块在补上人之前不会接活。"))


__all__ = ["StaffPlugin"]