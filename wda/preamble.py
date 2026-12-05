"""开工前奏 —— 每次调用模型之前都要拼进 System Prompt 的东西。

用户的原话：
    「每次它在文件夹里开始工作之前，都会读一遍这个记忆」

所以这里不是「相关时召回」，而是**无条件全读**。拼进去的有两块：

    档案 profile  用户手写的硬性规定（权限、网关、插件、画像、偏好）
    技能 skills   命中触发词的技能指令 + 档案里声明「每次加载」的技能

调用点覆盖**所有**会调模型的地方，一个都不能漏：
    普通对话 / 情感陪伴 / 办公规划 / 结果校验 / 系统指令解析

代价是每个请求多几百到几千 token。这是刻意的取舍 ——
「它记得我说过不要用 .bat」比省这点 token 重要得多。
"""

from __future__ import annotations

from .logging_setup import get_logger
from .profile import get_profile
from .skills import get_skills

log = get_logger("preamble")


def profile_block(uid: str) -> str:
    """档案块。坏掉就返回空串 —— 档案有问题不能拖垮对话。"""
    try:
        return get_profile(uid).render()
    except Exception as exc:  # noqa: BLE001
        log.warning("档案渲染失败：%s", exc)
        return ""


def skills_block(uid: str, text: str = "", extra_ids: list[str] | None = None) -> str:
    """技能块：档案常驻 + 岗位绑定 + 本条消息触发词命中的技能。"""
    try:
        auto = get_profile(uid).auto_skills()
        merged = list(dict.fromkeys([*(auto or []), *(extra_ids or [])]))
        return get_skills().render_prompt(text, extra_ids=merged)
    except Exception as exc:  # noqa: BLE001
        log.warning("技能渲染失败：%s", exc)
        return ""


def employee_block(employee_id: str, text: str = "") -> str:
    """数字员工上下文：岗位职责与其绑定的 Skill，缺失时返回空串。"""
    try:
        from .device_skills import employee_context, employee_skill_ids

        employee = employee_context(employee_id)
        if not employee:
            return ""
        skill_text = get_skills().render_prompt(text, extra_ids=employee_skill_ids(employee_id))
        lines = [
            "## 当前数字员工",
            f"- 名称：{employee.get('name', employee_id)}",
            f"- 岗位：{employee.get('role', '')}",
            f"- 职责：{employee.get('duty', '')}",
            f"- 工具权限组：{employee.get('tool_policy', '')}",
            f"- 本轮只允许调用该岗位授权的工具；未授权工具即使模型提出也必须拒绝。",
            "- 相同工具和参数不得重复调用；已有结果足够时立即输出总结，不空转。",
            "- 这是可配置岗位上下文，不代表已经连接任何真实设备。",
        ]
        prompt = str(employee.get("system_prompt") or "").strip()
        if prompt:
            lines.extend(["", "## 岗位专业指令", prompt])
        workflow = employee.get("workflow")
        if isinstance(workflow, list) and workflow and "工作流程" not in prompt:
            lines.extend(["", "## 岗位工作流程"])
            lines.extend(f"{index}. {step}" for index, step in enumerate(workflow, 1))
        quality_checks = employee.get("quality_checks")
        if isinstance(quality_checks, list) and quality_checks and "交付自检" not in prompt:
            lines.extend(["", "## 交付自检"])
            lines.extend(f"- {item}" for item in quality_checks)
        try:
            from .collab import worker_block

            worker = worker_block()
            if worker:
                lines.extend(["", worker])
        except Exception as exc:  # noqa: BLE001
            log.warning("执行者边界说明没加载：%s", exc)
        if skill_text:
            lines.extend(["", skill_text])
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        log.warning("数字员工上下文渲染失败：%s", exc)
        return ""


def collab_block(employee_id: str = "") -> str:
    """板块协作的用法说明。**板块工具没挂上就返回空串** ——
    给模型讲一段它调不到的工具，只会换来一句「我没有这个能力」。

    >> 为什么光靠工具描述不够 <<
    ``subagent.run`` 一直都在那儿，模型熟悉它：遇到「几件事同时做」就用它。
    而它**没有审阅闸门**、也不按板块指派负责人 ——
    用户要的「各板块分头做、主 Agent 审完再汇报」会悄悄退化成「跑了几个子任务」。
    这段把选择说死：按板块派、只派需要的那几块、没过只打回那一块。

    >> 为什么每轮都带 <<
    派活是每轮都可能发生的事。少这一段，模型是否协作取决于它这轮想不想得起来 ——
    正是「有时分工有时自己全干」的来源。约 300 token，
    在 :func:`system_parts` 里单列一条 ``sys_domains``，别让它变成隐形开销。
    """
    try:
        from . import toolkit

        if "domain.dispatch" not in toolkit._delegation_tools():
            return ""
        # 岗位拿不到委派工具时（桌面操作、纯命令）不说这段：
        # 讲了它也只能照着调，然后撞在权限闸门上。
        allowed = toolkit._employee_tool_policy(str(employee_id or ""))[1]
        if allowed is not None and "domain.dispatch" not in allowed:
            return ""
        from .device_skills import domain_rows

        rows = domain_rows()
    except Exception as exc:  # noqa: BLE001
        log.warning("板块协作说明渲染失败：%s", exc)
        return ""
    if not rows:
        return ""
    boards = "、".join(f"{r['id']}={r['name']}（{r['employee_name']}）" for r in rows)
    try:
        from .collab import contract_block

        contract = contract_block()
    except Exception as exc:  # noqa: BLE001
        log.warning("主管合同说明没加载：%s", exc)
        contract = ""
    return "\n".join([
        *([contract, ""] if contract else []),
        "## 板块派活（要「各板块分头做、你审完再汇报」时走这条）",
        f"- 板块与执行者：{boards}。记不准就先调 domain.list，别照记忆猜板块名。",
        "- 用 domain.dispatch **只派需要的那几块**，一条一个板块。"
        "任务写全：goal（做什么）、acceptance（验收清单，3-6 条能逐条打勾的标准）、"
        "not_do（不要做什么，防止越界/重复劳动）、output_format（交付成什么样）。"
        "**验收标准由你自己写**，不能留给执行者说「做好了」；"
        "没有 acceptance 或 done_when 的派活会被服务端直接拒绝。"
        "只写一句「研究一下」会让几块做重复的事 —— 这是多 Agent 最常见的浪费。",
        "- **方向由你定**：员工不能改总目标、不能扩范围、不能加板块；"
        "它提出这类要求时当作请示，涉及用户目标的改动回来问 CEO。",
        "- 拍板后用 team.decide 把方向写成一条已批准决策；同一件事用同一个 key，"
        "改主意时覆盖旧决策。for_boards 可以只给相关板块看，"
        "别把只跟财务有关的口径发给写文档的那块。",
        "- 共享档位用 share 指定：approved（默认，只共享已批准事实/决策/已审结论/产物）、"
        "brief（只给目标，不看白板）、none（互不共享）。"
        "推理过程、工具原始输出、草稿、未审结论在任何档位下都不共享，"
        "所以你也不用把自己的思考过程复述给员工。",
        "- 你不能指定员工，也不能给板块扩权：板块归谁、有什么权限由配置决定；"
        "不属于任何板块的同构活才用 subagent.run。",
        "- 每块交回来都会由服务端单独审阅一次：结果里 ``ok`` 为真才可以说「都做完了」，"
        "未通过的板块会把要改的点原样带回来 —— 那些话要带给用户，不要自己抹平。",
        "- 只有审阅通过的结论/产物才会进团队白板；未通过的不进，别在下一轮把它当事实用。",
        "- 哪块有问题就 domain.rework 只打回那一块（带 batch 和审阅意见），不要整批重派；"
        "自动返工用满还没过，就带原因来问用户，不要继续耗。",
        "- 结果里每块都给了会话键（<通道>:sub:<板块>:<批次>），"
        "用户想单独跟某一块说话时把这个键给他。",
    ])


def forum_block(employee_id: str = "") -> str:
    """聊天室的用法说明。工具没挂上、或岗位拿不到时返回空串。

    >> 为什么要单独一段 <<
    这个功能的开关在**用户嘴里**（「开个房间让几台模型讨论一下」），
    不在配置里。少这一段，模型遇到分歧照样会自己挑一个方案做完 ——
    表现就是「我明明说了要讨论，它讨论个屁」。
    和 :func:`collab_block` 同一个道理：工具挂着不等于会被用。

    成本必须在这里说死：一次讨论 = 人数 × 2~3 次模型调用。
    不写的话它会为了「稳妥一点」随手开八个人的房。
    """
    try:
        from . import toolkit

        tools = toolkit._forum_tools()
        if "forum.start" not in tools:
            return ""
        allowed = toolkit._employee_tool_policy(str(employee_id or ""))[1]
        if allowed is not None and "forum.start" not in allowed:
            return ""
    except Exception as exc:  # noqa: BLE001
        log.warning("聊天室说明渲染失败：%s", exc)
        return ""
    return "\n".join([
        "## 聊天室（用户想「几种方案摆一起比较」时用这条）",
        "- 触发条件：方向上有分歧、用户明确要讨论、或你判断这个选择事后很难改。"
        "已经知道怎么做的活别开房间，直接 domain.dispatch。",
        "- forum.start 只填 topic 就行，默认请六位板块负责人（同一模型、不同岗位视角）；"
        "要跨模型得先 forum.list 看有哪些模型名，**别照记忆猜**。",
        "- 成本：人数 × 2~3 次模型调用，一次几十秒到几分钟。别为「稳妥一点」凑八个人。",
        "- **房间里的人没有任何工具权限**：只出方案，不落地。"
        "结论要执行仍回 domain.dispatch 走审阅闸门。",
        "- 只有返回里写「结论」才是多数通过；写「没有共识」就是平局 —— "
        "把分歧原样带给用户，不要替 TA 挑一个，也不要把「没人反对」说成「一致同意」。",
        "- 默认那六位坐的是**同一台模型**。别把它汇报成「几家大模型各自独立同意」—— "
        "那只说明同一模型换了六个立场，不说明几个独立来源互相印证。",
    ])


def staff_block(employee_id: str = "") -> str:
    """主 Agent 管人的说明。**只在主对话那一路出现**。

    用户原话：「负责和我们对话那个，有操控其他剩下 5 个 Agent 的所有权限，
    哪怕是装什么 skill、给什么权限都 OK」。

    工具挂着不等于会被用：没有这段，遇到「给设计那个员工加个周报技能」
    它会说「我改不了别人的配置」—— 而 ``staff.*`` 明明就在清单里。
    同时把边界写死：能改的是技能/权限组/启停，**不能改身份，也不能给自己加权限**。
    """
    if str(employee_id or "").strip():
        return ""
    try:
        from . import toolkit

        if "staff.list" not in set(toolkit._plugin_tool_index()):
            return ""
    except Exception as exc:  # noqa: BLE001
        log.warning("员工管理说明渲染失败：%s", exc)
        return ""
    return "\n".join([
        "## 管人：你可以调整其他数字员工的技能与权限",
        "- 先 staff.list 看真实 id、岗位、权限组和已挂技能，**不要照记忆猜**。",
        "- 能改三样：staff.set_skills（换整套技能）、staff.set_tools（换权限组）、"
        "staff.enable（启停）。工具权限组只有 coding / desktop / office / skills / command，"
        "**没有「全部」这一档**。",
        "- 不能改员工 id、不能改内置标记、**不能给自己加权限**（你没有这条路径）。",
        "- 放宽权限是有代价的：某个员工从 skills 换成 desktop，它以后就能碰屏幕和鼠标。"
        "改之前把代价说给用户听；用户没点头就不要放宽。",
        "- 改完要汇报：改了谁、从什么改成什么、为什么、下一轮什么时候生效。",
        "- 派活仍然走 domain.dispatch；staff.* 只管「谁能做什么」，不替它干活。",
    ])


def self_rules_block(employee_id: str = "") -> str:
    """主 Agent 自己写的守则。只对主对话生效；员工会话读不到。"""
    if str(employee_id or "").strip():
        return ""
    try:
        from .plugins.selfprompt import render_block

        return render_block()
    except Exception as exc:  # noqa: BLE001
        # 读不到就当没写：守则是附加项，不能因为它影响主线对话。
        log.warning("自定守则没加载：%s", exc)
        return ""


def preamble(uid: str, text: str = "") -> str:
    """开工前奏。空档案 + 空技能时返回空串，调用方据此跳过拼接。"""
    parts = [p for p in (profile_block(uid), skills_block(uid, text)) if p]
    return "\n\n".join(parts)


def with_preamble(system: str, uid: str, text: str = "", *,
                  with_ask: bool = True, employee_id: str = "",
                  with_domains: bool = True, with_forum: bool = True) -> str:
    """把前奏拼到 System Prompt 前面。

    放**前面**是有意的：档案里写的是硬性规定，位置靠前权重更高。

    ``with_ask`` 默认开：带上「不确定就问」的用法说明。
    以前这段只由 ``_handle_chat`` 单独拼一次，其他四个模式拿不到，
    也就是「询问」这个核心能力**只在一个模式里存在**。现在补上。
    定时任务、后台无人值守任务要传 ``with_ask=False`` ——
    问了没人答，模型会停下来等一个不会来的回复。

    ``with_domains`` 带出板块协作说明（:func:`collab_block`）。
    只把一句话分类成动作的那些调用要传 False：它不参与派活，
    带上只是每句多花那 300 token。

    ``with_forum`` 同理带出聊天室说明（:func:`forum_block`）。
    这段比板块那段短，但一样是「工具挂着不一定会被用」的补丁。
    """
    pre = preamble(uid, text)
    if employee_id:
        staff = employee_block(employee_id, text)
        if staff:
            pre = (pre + "\n\n" + staff) if pre else staff
    domains = collab_block(employee_id) if with_domains else ""
    if domains:
        pre = (pre + "\n\n" + domains) if pre else domains
    staff = staff_block(employee_id)
    if staff:
        pre = (pre + "\n\n" + staff) if pre else staff
    self_rules = self_rules_block(employee_id)
    if self_rules:
        pre = (pre + "\n\n" + self_rules) if pre else self_rules
    forum = forum_block(employee_id) if with_forum else ""
    if forum:
        pre = (pre + "\n\n" + forum) if pre else forum
    if with_ask:
        try:
            from .ask import describe as ask_describe

            ask_text = ask_describe()
            if ask_text:
                pre = (pre + "\n\n---\n\n" + ask_text) if pre else ask_text
        except Exception as exc:  # noqa: BLE001
            log.warning("询问机制说明没加载：%s", exc)
    if not pre:
        return system
    return pre + "\n\n---\n\n" + system


def memory_block(uid: str, text: str, topk: int = 6) -> str:
    """长期记忆块（按相关性召回）。和档案不同，这个是**有条件**带出的。"""
    try:
        from .memory import get_memory

        block = get_memory(uid).to_prompt_block(text, topk)
        return "" if block.startswith("（") else block
    except Exception as exc:  # noqa: BLE001
        log.warning("记忆渲染失败：%s", exc)
        return ""


def system_parts(uid: str, text: str = "", *, with_code: bool = True,
                 with_ask: bool = True, employee_id: str = "") -> dict[str, str]:
    """把「每轮都要带上的固定开销」分段返回。

    为什么要分段：这部分是**隐形大户**。用户会奇怪「我才聊了三句怎么就 30%」，
    答案通常就在这儿 —— 人设、档案、技能、工具说明、项目结构，
    每一样都不大，加起来可能就上万 token，而且**每一轮都要重发一遍**。

    分段的另一个用处是**处理方式不同**：
      · 档案太长   -> 去精简档案
      · 技能太多   -> 关掉用不上的
      · 工具说明   -> 只有在用代码能力时才带（这是可优化的点）

    ``with_code`` 为真时把工具说明书和项目结构也算上 —— 它们是代码任务
    才会带的东西，但一个代码项目里这部分经常比人设还大。

    ``with_ask`` 为真时带上「不确定就问」的用法说明。
    **默认开着**，因为历史上它只接在普通对话一路（`app.py` 的 `_handle_chat`），
    结果 coding / office / system / companion 四个模式**一个都没有询问卡片** ——
    而最需要确认的代码任务（改用户项目、删文件）恰恰问不出来。
    放这里是唯一能一次覆盖全模式的地方：所有模式都走 ``with_preamble``。

    没有交互对象的场合要关掉（定时任务、无人值守的后台任务）——
    那时候问了没人答，只会让模型停下来等一个不会来的回复。

    ``employee_id`` 只为算准 ``sys_domains`` 与 ``sys_forum`` 那两条：
    板块协作和聊天室的说明只对拿得到对应工具的岗位出现，
    用量面板报的必须是真发出去的东西。
    """
    parts: dict[str, str] = {}

    # 人设 + 输出规范
    try:
        from .ai.prompts import OUTPUT_STYLE, load_persona

        persona = (load_persona() or "").strip()
        parts["sys_persona"] = (persona + "\n\n" + OUTPUT_STYLE) if persona else OUTPUT_STYLE
    except Exception as exc:  # noqa: BLE001
        log.debug("读人设失败：%s", exc)

    # 询问机制 —— 「不确定」是这个Agent 的核心行为，不该只在一个模式里有
    if with_ask:
        try:
            from .ask import describe as ask_describe

            parts["sys_ask"] = ask_describe()
        except Exception as exc:  # noqa: BLE001
            # 同上：少这一段，模型就会改成自己猜 —— 不报错，只是不问了。
            log.warning("询问机制说明没加载：%s", exc)

    # 用户档案
    parts["sys_profile"] = profile_block(uid)

    # 板块协作说明 —— 板块工具没挂上时它是空串，这里也就没这一条
    parts["sys_domains"] = collab_block(employee_id)

    # 员工管理说明 —— 只有主对话那一路才有
    parts["sys_staff"] = staff_block(employee_id)

    # 主 Agent 自己写的守则 —— 每轮都带，员工会话为空
    parts["sys_self"] = self_rules_block(employee_id)

    # 聊天室说明 —— 同上，单列一条是因为它每轮真的会发出去
    parts["sys_forum"] = forum_block(employee_id)

    # 技能指令
    parts["sys_skills"] = skills_block(uid, text)

    if with_code:
        # 工具说明书 —— 只有在用代码能力时才带
        try:
            from .coding.tools import TOOL_SPEC

            parts["sys_tools"] = TOOL_SPEC
        except Exception as exc:  # noqa: BLE001
            # >> 原来是 pass <<
            # 这里不补日志的表现：模型**少了代码工具的说明书**，
            # 但对话一切正常 —— 要到「模型老是写不对代码」才发现真相。
            # 降级可以，痕迹必须留。
            log.warning("代码工具说明书没加载：%s", exc)

        # 项目结构 —— 只有目标看起来是代码项目时才带
        try:
            from .coding.workspace import Workspace, find_project_root
            from .config import DATA_DIR

            root = find_project_root(DATA_DIR)
            # shared：与 /api/state、写工具共用同一实例 + TTL 缓存。
            # 各自 new 一个 = 各自全量扫一遍文件树（一天几万条扫描日志）。
            ws = Workspace.shared(root)
            if len(ws.scan().files) >= 3:
                parts["sys_repo"] = ws.repo_map()
        except Exception as exc:  # noqa: BLE001
            log.warning("项目结构没扫出来：%s", exc)

    return {k: v for k, v in parts.items() if v}


def denied_keywords(uid: str) -> list[str]:
    """档案「操作电脑的权限」里声明的禁止项，交给安全闸门。"""
    try:
        return get_profile(uid).denied_keywords()
    except Exception:  # noqa: BLE001
        return []


__all__ = [
    "collab_block",
    "denied_keywords",
    "forum_block",
    "memory_block",
    "preamble",
    "profile_block",
    "self_rules_block",
    "skills_block",
    "staff_block",
    "system_parts",
    "with_preamble",
]
