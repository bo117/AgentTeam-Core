"""意图路由：规则优先 + AI 兜底。

为什么不直接全交给 AI
--------------------
1. **延迟**：「打开记事本」这种指令走一次网络往返就为了分类，用户等不起。
   规则命中耗时 <1ms，直接省掉一次 API 调用。
2. **确定性**：办公模式是最高优先级，这句话必须硬编码在代码里，
   不能赌模型每次都判对。
3. **省钱**：日常一半以上的消息不需要分类请求。

AI 兜底只在规则给不出结论时触发（分数为 0 或前两名接近）。
阈值都提出来成常量，方便按实际使用情况调。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .ai.client import extract_json, get_ai
from .ai.prompts import ROUTER_SYSTEM
from .logging_setup import get_logger
from .schemas import Mode

log = get_logger("router")

# ---------------------------------------------------------------- 规则表

#: 办公模式权重最高 —— 用户明确要求「办公模式最高优先级」
_RULES: dict[Mode, list[tuple[str, float]]] = {
    Mode.OFFICE: [
        # 强特征：出现这些词几乎一定是办公任务
        (r"excel|xlsx?|\.xls\b|表格|工作表|单元格|数据透视|透视表|图表|公式",
         3.0),
        (r"ppt|pptx?|幻灯片|演示文稿|slides?\b|母版|版式", 3.0),
        (r"报表|年报|月报|周报|财务表|对账单|台账|汇总表", 2.5),
        (r"数据清洗|去重|合并表|合并文件|多表合并|拆表|分类汇总", 2.5),
        # 文件指代 + 泛化的数据处理动词：一起出现才算数，
        # 避免「表示」「表达」里的「表」被误判
        (r"(这个|那个|这张|那张|这份|那份|刚才那个|刚才的)\s*"
         r"(表|表格|文件|文档|数据|excel|Excel|ppt|PPT)", 2.2),
        (r"汇总|统计|求和|合计|总计|分组汇总|平均值|排序|筛选|清洗|透视", 1.6),
        (r"报告|文档|docx?|\.doc\b|简历|方案书|会议纪要", 1.6),
        (r"生成|制作|做一个|做个|写一份|改成|修改|编辑|导出|转换成|分析一下",
         0.8),
        (r"office|wps|kdocs", 1.5),
    ],
    Mode.SYSTEM: [
        (r"截图|截个屏|截屏|屏幕截图|screen\s*shot|截图给我|拍个屏", 3.0),
        (r"打开|启动|开一下|关掉|关闭|退出|结束进程|杀掉|杀了", 1.6),
        (r"运行|执行|跑一下|命令行|cmd|powershell|终端|shell", 2.0),
        (r"查看文件|看下文件|目录|文件夹|有多少文件|文件列表|磁盘", 1.8),
        (r"进程|内存占用|cpu|显卡|电量|电池|电脑状态|系统信息|硬盘", 2.2),
        # 电脑「卡」类抱怨 -> 看进程占比，这个是最有用的回应
        (r"好卡|很卡|太卡|卡顿|卡死|有点卡|慢死|卡不卡|电脑(好|很|太)?卡", 2.4),
        (r"桌面|d盘|c盘|下载文件夹|路径", 0.8),
        # >> 建文件 / 写文件 / 保存文本 = 文件操作，不是办公文档 <<
        # 2026-10-21 实测：「在数据/工作区建一个 test.txt，内容写 hello」
        # 被判成 office（0.95）→ 走 excel.codegen → 审计拦截 → 任务失败。
        # 判据要写死：文本文件属于文件系统操作，Excel/PPT/Word 才叫办公。
        (r"建(一个|个)?[^，。]{0,12}\.(txt|md|json|log|csv)|"
         r"新建文件|创建文件|"
         r"写(一个|个)?[^，。]{0,12}\.(txt|md)|"
         r"保存到|写入|追加到|存成|存为", 2.8),
        (r"记事本|notepad|浏览器|chrome|edge|计算器|资源管理器|任务管理器", 1.4),
    ],
    Mode.COMPANION: [
        # 情绪词
        (r"难过|伤心|委屈|失落|沮丧|emo|崩溃|想哭|哭了|眼泪|心里堵", 3.0),
        (r"焦虑|压力|紧张|害怕|担心|慌|睡不着|失眠|烦躁|烦死|累死|好累|疲惫|心累",
         2.6),
        (r"孤独|寂寞|没人|一个人|孤单|空虚", 2.4),
        (r"生气|愤怒|气死|讨厌|恨|不爽|憋屈", 2.2),
        (r"开心|高兴|快乐|太好了|爽|舒坦|幸福", 1.8),
        (r"想倾诉|聊聊|陪陪|听我说|说说心里话|只有你|不知道跟谁", 3.0),
        (r"我该怎么办|撑不住|扛不住|没意思|不想|放弃|绝望", 3.2),
        (r"理解我|懂我|安慰", 2.0),
    ],
}

#: 控制类命令。分两种写法：
#:   整句命中（「帮助」「状态」）—— 后面必须是空白/结尾/冒号
#:   带参数（「新建任务 买菜」「完成 3」）—— 命令词后面跟空格
#:
#: 注意不能只写「^(帮助|...)$」—— 那样「新建任务 xxx」永远匹配不上。
#: 也不能不要边界 —— 「完成度不错」会被当成「完成」命令。
_CMD_WORDS = (
    # 基础
    r"帮助|help|菜单|状态|系统状态|模式|切换模式|"
    # 记忆
    r"记忆|记忆库|查看记忆|清空记忆|重置记忆|忘记|"
    # 配置
    r"配置|设置|provider|模型|换个模型|当前模型|重载|reload|重启|"
    r"日志|日志路径|审计|安全审计|自检|健康检查|"
    # 任务
    r"任务|我的任务|任务清单|新建任务|加任务|添加任务|完成任务|完成|"
    r"删除任务|清空已完成|"
    # 空间
    r"空间|我的空间|空间列表|新建空间|创建空间|切换空间|进入空间|"
    r"删除空间|当前空间|"
    # 档案
    r"档案|我的档案|档案路径|档案文件|记下|记住|"
    # 技能 / 插件
    r"技能|技能列表|插件|插件列表|安装技能|装技能|卸载技能|"
    # 定时任务
    r"定时任务|定时任务列表|新建定时任务|加定时任务|删除定时任务|"
    r"暂停定时任务|启用定时任务|定时|"
    # 资料库
    r"资料库|文件库|所有文件|"
    # 能力清单
    r"工具|工具列表|能力|能力清单|会什么|会做什么|功能列表|"
    r"体检|能力体检|成熟度|多强|等级|"
    # 微信
    r"微信|接入微信|连接微信|微信怎么接|扫码|"
    # 上下文
    r"上下文|压缩上下文|压缩|清空对话|"
    r"清理工具输出|清理工具结果|清理文件内容|清除工具输出"
)

_COMMAND = re.compile(
    rf"^\s*[/／]?\s*(?:{_CMD_WORDS})(?:\s|$|[:：])",
    re.IGNORECASE,
)

#: 明确的「用户要求确认/取消」信号（由安全闸门消费，这里只做识别）
_CONFIRMISH = re.compile(r"^\s*(确认执行|确认|确定执行|取消|算了|不要了|否)\s*[。.!！]?\s*$")

#: 简单寒暄，直接判 chat，连 AI 分类都省了
_GREET = re.compile(
    r"^\s*(你好|您好|hi|hello|hey|在吗|在么|在不在|早上好|中午好|晚上好|晚安|早安|"
    r"谢谢|thanks|thx|好的|嗯|哦|收到|ok)\s*[~～。.!！?？]*\s*$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- 结果


@dataclass
class RouteDecision:
    mode: Mode
    confidence: float
    reason: str
    scores: dict[str, float] = field(default_factory=dict)
    source: str = "rule"  # rule | ai | default
    supplied_text_only: bool = False
    handoff_draft: bool = False
    team_workflow: bool = False

    def explain(self) -> str:
        top = sorted(self.scores.items(), key=lambda x: -x[1])[:3]
        s = " ".join(f"{k}={v:.1f}" for k, v in top if v > 0)
        return f"{self.mode.value}({self.source}, {self.confidence:.2f}) {self.reason} [{s}]"


#: 规则得分低于此值时交给 AI
_RULE_MIN_SCORE = 1.5
#: 前两名分差小于此值时视为模糊，交给 AI
_RULE_AMBIGUOUS_GAP = 0.8


def _rule_scores(text: str) -> dict[str, float]:
    scores: dict[str, float] = {}
    for mode, rules in _RULES.items():
        total = 0.0
        for pat, weight in rules:
            if re.search(pat, text, re.IGNORECASE):
                total += weight
        if total > 0:
            scores[mode.value] = total
    # 办公模式优先级加成：用户要求「办公最高优先级」
    if Mode.OFFICE.value in scores:
        scores[Mode.OFFICE.value] *= 1.5
    return scores


def requests_team_dispatch(text: str) -> bool:
    """仅将用户明确的分派请求送往主管；不把介绍、引用或否定当成派单。"""
    for sentence in re.split(r"[。！？；\n!?;]", str(text or "")):
        if re.search(r"(?:不要|别|无需|不必|禁止|不想)(?:再|实际|帮我)?\s*(?:调用|启动|调度|安排|让|派|交给|使用|组织|协调|分派|进行|做)", sentence) and not re.search(r"[，,]\s*(?:请|帮我|麻烦)", sentence):
            continue
        if re.search(r"(?:什么是|介绍|解释|举例|怎么用|如何使用|不能|为何|为什么|能否)(?:.{0,12})(?:数字员工|板块派活|团队协作|domain\.dispatch)", sentence, re.I):
            continue
        explicit = re.search(
            r"(?:用|调用|使用)\s*(?:板块派活(?:工具)?|domain\.dispatch)(?:\b|(?=[\u4e00-\u9fff]))|"
            r"(?:请|帮我|麻烦)?(?:调度|安排|组织|协调|分派|派遣|让|交给)\s*(?:这些|几个|不同的|多名|多位|两名|三名|相关)?(?:数字员工|子员工|子智能体|多个板块)|"
            r"(?:请|帮我|麻烦)(?:用|进行|启动|发起)\s*(?:多板块协作|团队协作)|"
            r"(?:请|帮我|麻烦)(?:按|分)板块(?:分工|派活|派单|分派|执行)", sentence, re.I)
        if explicit:
            before = sentence[max(0, explicit.start() - 18):explicit.start()]
            if not re.search(r"(?:不要|不用|别|禁止|无需|不必|不想|不能)\s*(?:请|再|实际)?\s*$", before):
                return True
    return False


def requests_workflow(text: str) -> bool:
    """识别明确委托且要求核验的工作，不把提案或问法当作执行授权。"""
    t = str(text or '').strip()
    if not re.match(r'^(?:请(?:你)?|麻烦(?:你)?|能帮我|帮我|替我|给我|把|先|查一下|核对一下|看一下|检查一下)', t):
        return False
    t = re.sub(r'(?:不|不要|禁止)执行(?:任何)?命令', '', t)
    if re.search(r'(?:只(?:要|需|想)?(?:给|写|列|说|解释|拟|出|起草)?(?:思路|建议|方案|计划|示例)|不要(?:实际|动手|拆|调度|分工|执行|跑测试)|别(?:执行|动手|拆|派|改|跑)|仅供参考|假设|举例|怎么|如何)', t):
        return False
    return bool(re.search(r'(?:并行|分别|先.{2,70}(?:再|然后)|顺手|一并|复盘|排查)', t, re.S)
                and re.search(r'(?:验收|验算|核验|核对|校验|自检|跑.{0,8}测试|验证)', t)
                and re.search(r'(?:汇总|整理|读取|写入|输出|生成|交付|保存|修复|核对|统计|登记|分流)', t))


def route_by_rules(text: str) -> RouteDecision | None:
    """纯规则路由。返回 None 表示规则给不出高置信结论。"""
    t = (text or "").strip()
    if not t:
        return RouteDecision(Mode.CHAT, 0.5, "空消息", source="default")

    if _CONFIRMISH.match(t):
        return RouteDecision(Mode.CONFIRM, 1.0, "确认/取消信号", source="rule")

    if _COMMAND.match(t):
        return RouteDecision(Mode.COMMAND, 1.0, "控制命令", source="rule")

    if _GREET.match(t) and len(t) <= 12:
        return RouteDecision(Mode.CHAT, 0.9, "寒暄", source="rule")

    if re.match(r"^请只根据我提供的讨论记录起草执行计划和验收标准，不调用任何工具，也不要执行。\s*(?:\n|$)", t):
        return RouteDecision(Mode.CHAT, 1.0, "讨论交接只起草文字", supplied_text_only=True, handoff_draft=True)

    if re.search(r"(摘要|总结|概括|整理)", t) and re.search(
        r"(仅|只)(使用|根据|依据)(我|用户)?(提供的|给出[的]?|上面[的]?)", t
    ) and not re.search(r"生成文件|保存到|导出|写入|\.docx\b|\.xlsx\b", t, re.IGNORECASE):
        return RouteDecision(Mode.CHAT, 1.0, "根据已提供材料生成文字",
                             supplied_text_only=True)

    # ---- 代码能力优先判
    from .modes.coding.handler import _resume_command, _task_command
    if _resume_command(t) is not None or _task_command(t) is not None:
        return RouteDecision(Mode.CODING, 1.0, "代码任务控制", source="rule")

    if requests_team_dispatch(t):
        return RouteDecision(Mode.CHAT, 1.0, "明确请求按板块派活", source="rule", team_workflow=True)

    from .toolkit import requested_mcp_servers
    if requested_mcp_servers(t):
        return RouteDecision(Mode.CHAT, 1.0, "明确请求调用 MCP 工具", source="rule")
    #
    # 为什么排在这儿（命令之后、闲聊和办公之前）：
    #   · 代码任务的判据最明确 —— 在指文件、在说改什么，误判成本也最低
    #   · 它是本项目的第一能力，路由上就该让它先挑
    # 判据在 wda/modes/coding/handler.py 里，是**纯本地**的关键词判断，
    # 不调模型（快、免费、离线可用）。
    from .modes.coding.handler import looks_like_code

    if looks_like_code(t):
        return RouteDecision(Mode.CODING, 0.85, "代码任务", source="rule")

    if requests_workflow(t):
        return RouteDecision(Mode.CHAT, 0.95, "委托多步骤工作并要求核验", team_workflow=True)

    scores = _rule_scores(t)
    if not scores:
        return None

    ranked = sorted(scores.items(), key=lambda x: -x[1])
    top_mode, top_score = ranked[0]
    if top_score < _RULE_MIN_SCORE:
        return None

    if len(ranked) > 1 and (top_score - ranked[1][1]) < _RULE_AMBIGUOUS_GAP:
        return None  # 太接近，让 AI 判

    conf = min(0.95, 0.55 + top_score / 10.0)
    return RouteDecision(Mode(top_mode), conf, "关键词命中", scores=scores, source="rule")


async def route(text: str, history: list[dict] | None = None) -> RouteDecision:
    """对外主入口：规则 -> AI -> 默认。"""
    decision = route_by_rules(text)
    if decision is not None:
        log.debug("路由(规则) %s", decision.explain())
        return decision

    ai = get_ai()
    if not ai.endpoint.ready:
        # 没有 Key 时不能白等，直接给个保守判断
        scores = _rule_scores(text)
        if scores:
            top = max(scores.items(), key=lambda x: x[1])
            return RouteDecision(
                Mode(top[0]), 0.4, "离线模式按关键词粗判", scores, source="rule"
            )
        return RouteDecision(Mode.CHAT, 0.3, "离线模式默认闲聊", source="default")

    msgs = [{"role": "system", "content": ROUTER_SYSTEM}]
    if history:
        msgs.extend(history[-4:])
    msgs.append({"role": "user", "content": text})

    try:
        data = await ai.chat_json(msgs, temperature=0.0)
        mode_str = str(data.get("mode", "chat")).lower()
        mode = Mode(mode_str) if mode_str in {m.value for m in Mode} else Mode.CHAT
        conf = float(data.get("confidence", 0.6) or 0.6)
        reason = str(data.get("reason", ""))[:40]
        log.debug("路由(AI) %s %s conf=%.2f", mode.value, reason, conf)
        return RouteDecision(mode, conf, reason, _rule_scores(text), source="ai")
    except Exception as exc:  # noqa: BLE001
        log.warning("AI 路由失败，回退默认：%s", exc)
        scores = _rule_scores(text)
        if scores:
            top = max(scores.items(), key=lambda x: x[1])
            return RouteDecision(Mode(top[0]), 0.4, "AI 失败按关键词粗判", scores, source="rule")
        return RouteDecision(Mode.CHAT, 0.3, "AI 失败默认闲聊", source="default")
