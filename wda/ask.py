"""询问（Ask）—— AI 遇到不确定的事，不许瞎猜，要问人。

为什么必须有这个
----------------
这是当前 Agent 最大的通病：**不确定就自己编**。
「你说的这个色调我没太清楚」—— 它不问，直接按自己的理解做完，
用户拿到结果才发现方向错了，前面所有工作白费。

对应的设计（用户 2026-10-13 明确要求）：

1. **触发**：AI 遇到不确定的问题时主动发起询问
2. **选项**：保底 2 个（例：「你说的色调是 XXX 还是 XXX？」）
3. **交互**：用户勾选 → 点「下一步」
4. **补充建议**：下一步带一个建议输入框，**不填也能过**
   —— 但必须存在。逼着模型说「我建议 A，理由是…」，
   这一句话往往就是用户真正要的信息。

和「安全确认」的区别
--------------------
- 安全确认：动作**危险**，答错了会出事（删文件、跑命令），必须拦
- 询问：动作**不确定**，答错了只是白做，但会白做

所以**不能复用同一套**：混在一起会让模型一遇到「要不要我先看看目录」就弹确认框，
那不是询问，是骚扰。

数据流
------
    模型产出 <ask> JSON
        ↓
    app 拦截 → 存进 Inbox（内存，按 session）
        ↓
    WebSocket 推给前端 → 渲染成勾选卡片
        ↓
    用户勾选 + 可选补充 → 点下一步
        ↓
    回传 ``操作编号|选项|补充`` → app 还原成一条「用户消息」
        ↓
    重新进模型（这次它拿到确定的答案了）

为什么走「还原成用户消息」而不是挂起状态机
-------------------------------------------
挂起会把状态变复杂（超时、取消、恢复、并发）。
而 Agent 的对话本来就是「上下文即状态」——
把答案作为一条消息塞回去，模型自然就接上了，还顺便留在历史里可回看。
"""

from __future__ import annotations

import json
import itertools
import os
import re
import tempfile
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

from .logging_setup import get_logger

log = get_logger("ask")

#: 一次询问最多等多久（秒）。超时后模型按「默认建议」继续，不卡死。
ASK_TTL = 900.0

#: 单次询问最多几个选项。多了没法一眼看完，也说明模型没想清楚。
MAX_OPTIONS = 5

#: 一个会话最多积压几个待答询问。
#: 超过就丢最早的 —— 模型一次问这么多，本身就是没想清楚，
#: 但**丢的时候必须记日志**，静默丢掉会让人以为模型没问。
_MAX_QUEUE = 4

#: 模型输出里 <ask> 块的标签。故意用不常见的名字 ——
#: 万一模型自己在正文里写了 <ask>，我们能分辨出来那是「引用」不是「发起」。
_TAG_OPEN = "<ask>"
_TAG_CLOSE = "</ask>"

_ASK_BLOCK = re.compile(
    re.escape(_TAG_OPEN) + r"\s*(\{.*?\})\s*" + re.escape(_TAG_CLOSE),
    re.S,
)


@dataclass
class AskOption:
    """一个可选项。``hint`` 是给这句话的补充说明。"""

    text: str
    hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "hint": self.hint}


@dataclass
class Ask:
    """一次待回答的询问。"""

    id: str
    session_key: str
    question: str
    options: list[AskOption]
    #: 模型自己的建议（不一定选它，但要说出来）
    suggest: str = ""
    #: 为什么问 —— 让人知道「这个不确定会影响到什么」
    reason: str = ""
    created: float = field(default_factory=time.time)
    operation_id: str = ""
    #: 绑定到发起询问时的员工身份；空值表示普通用户询问。
    employee_id: str = ""

    def expired(self) -> bool:
        return time.time() - self.created > ASK_TTL

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "operation_id": self.operation_id,
            "employee_id": self.employee_id,
            "question": self.question,
            "reason": self.reason,
            "options": [o.to_dict() for o in self.options],
            "suggest": self.suggest,
            "ttl_left": max(0, int(ASK_TTL - (time.time() - self.created))),
        }

    def render(self) -> str:
        """转成给模型看的文本（回填答案时用）。

        刻意用「用户已经明确回答」的语气 —— 模型看到「待确认」
        会再问一遍，来回打转。
        """
        picked = getattr(self, "_picked", "")
        extra = getattr(self, "_extra", "")
        lines = [f"【已确认】{self.question}"]
        if self.reason:
            lines.append(f"（我问这句是因为：{self.reason}）")
        lines.append("")
        lines.append("你的回答：")
        for o in self.options:
            mark = "✓ " if o.text == picked else "  "
            hint = f"　—— {o.hint}" if o.hint else ""
            lines.append(f"{mark}{o.text}{hint}")
        # >> 这里原来漏了一种情况<<
        # 用户没点选项，而是自己写了个说法。原来的实现只把选项列一遍，
        # **他写的那句话就消失了** —— 而那句话往往比他点某个选项更重要
        # （比如他说「都不是，我要的是能改色的」）。
        # 「选项都不是」也是一种有效回答，不能当成噪音丢掉。
        if picked and picked not in {o.text for o in self.options}:
            lines.append(f"✓ {picked}　（你直接写的，不在选项里）")
        if extra:
            lines += ["", f"你补充的：{extra}"]
        return "\n".join(lines)


class AskInbox:
    """按 session 存待回答的询问，并在进程重启后恢复未过期状态。**每个 session 一个队列。**

    历史上这里刻意只存最后一个，理由是「同时问两个问题没有意义，用户只能一次答一个」。
    **那个前提不成立** ——
    前端本来就按列表渲染多张卡片，回传也带ask_id 可以分清是哪一张。
    只存一个的真实后果是：

    - 模型一次问两件事（比如「改哪个目录」+「按什么标准改」），
      第二张覆盖第一张，**用户看到的第一张直接消失**；
    - 更糟的是「消失」没有任何提示 —— 他不知道刚才有个问题被冲掉了。

    改成队列后：
    - ``peek`` 返回队首（未过期时），保持原语义；
    - ``take_all`` 一次取出全部并清空 —— 回填给模型时**按顺序全部拼上**，
      因为「还原成用户消息」本来就是一次性把答案说清。
    - 过期��逐个丢弃，不影响其余的。
    """

    def __init__(self, persist_dir: Path | None = None) -> None:
        self._items: dict[str, list[Ask]] = {}
        self.persist_dir = persist_dir

    def _path(self, session_key: str) -> Path | None:
        if self.persist_dir is None:
            return None
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_key)
        return self.persist_dir / f"{safe}.json"

    def _save(self, session_key: str) -> None:
        path = self._path(session_key)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "session_key": session_key,
                "items": [{
                    "id": a.id,
                    "session_key": a.session_key,
                    "question": a.question,
                    "reason": a.reason,
                    "options": [o.to_dict() for o in a.options],
                    "suggest": a.suggest,
                    "created": a.created,
                    "operation_id": a.operation_id,
                    "employee_id": a.employee_id,
                } for a in self._items.get(session_key, []) if not a.expired()]
            }
            fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001
            log.warning("询问状态落盘失败：%s", exc)

    def _load(self, session_key: str) -> list[Ask]:
        path = self._path(session_key)
        if path is None or not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            out: list[Ask] = []
            for item in data.get("items") or []:
                options = [AskOption(str(o.get("text") or ""), str(o.get("hint") or ""))
                           for o in item.get("options") or [] if isinstance(o, dict)]
                ask = Ask(
                    id=str(item.get("id") or new_id()),
                    session_key=str(item.get("session_key") or session_key),
                    question=str(item.get("question") or ""),
                    options=options,
                    suggest=str(item.get("suggest") or ""),
                    reason=str(item.get("reason") or ""),
                    created=float(item.get("created") or time.time()),
                    operation_id=str(item.get("operation_id") or ""),
                    employee_id=str(item.get("employee_id") or ""),
                )
                if ask.question and len(ask.options) >= 2 and not ask.expired():
                    out.append(ask)
            return out[:_MAX_QUEUE]
        except Exception as exc:  # noqa: BLE001
            log.warning("询问状态恢复失败：%s", exc)
            return []

    def _ensure_loaded(self, session_key: str) -> list[Ask]:
        if session_key not in self._items:
            self._items[session_key] = self._load(session_key)
        return self._items[session_key]

    def put(self, ask: Ask) -> Ask:
        q = self._ensure_loaded(ask.session_key)
        if len(q) >= _MAX_QUEUE:
            # 队列满了：丢最老的。模型一次问五张以上本身就是没想清楚，
            # 但**静默丢掉会让人以为模型没问** —— 所以记日志。
            dropped = q.pop(0)
            log.info("询问队列已满，丢弃最早的一个：%s", dropped.question[:40])
        q.append(ask)
        if len(q) > 1:
            log.info("同一会话累积了 %d 个待答询问，按顺序回答", len(q))
        self._save(ask.session_key)
        return ask

    def _first_valid(self, session_key: str) -> Ask | None:
        """取队首，顺手清掉过期的。"""
        q = self._ensure_loaded(session_key)
        if not q:
            return None
        now = time.time()
        while q and now - q[0].created > ASK_TTL:
            log.info("询问超时作废：%s", q[0].question[:40])
            q.pop(0)
        if not q:
            self._items.pop(session_key, None)
            self._save(session_key)
            return None
        return q[0]

    def peek(self, session_key: str, employee_id: str = "") -> Ask | None:
        a = self._first_valid(session_key)
        if a is not None and str(a.employee_id or "") != str(employee_id or ""):
            return None
        return a

    def peek_all(self, session_key: str, employee_id: str = "") -> list[Ask]:
        """看全部未过期且员工身份一致的询问，**不移除**。推送卡片用。"""
        now = time.time()
        return [a for a in self._ensure_loaded(session_key)
                if now - a.created <= ASK_TTL
                and str(a.employee_id or "") == str(employee_id or "")]

    def take(self, session_key: str, employee_id: str = "") -> Ask | None:
        """取与当前员工身份一致的队首并移除。"""
        a = self.peek(session_key, employee_id)
        if a is not None:
            q = self._ensure_loaded(session_key)
            if q and q[0] is a:
                q.pop(0)
            if not q:
                self._items.pop(session_key, None)
            self._save(session_key)
        return a

    def take_all(self, session_key: str, employee_id: str = "") -> list[Ask]:
        """一次取出全部未过期的询问，并清空队列。

        回填给模型时用这个 —— 答案是一次性说清的，
        拆成「答一个再等下一轮」会让模型在中间就开始动手。
        """
        out: list[Ask] = []
        now = time.time()
        q = self._ensure_loaded(session_key)
        left: list[Ask] = []
        for a in q:
            if now - a.created > ASK_TTL:
                log.info("询问超时作废：%s", a.question[:40])
            elif str(a.employee_id or "") == str(employee_id or ""):
                out.append(a)
            else:
                left.append(a)
        self._items[session_key] = left
        self._save(session_key)
        return out

    def drop(self, session_key: str) -> None:
        self._items.pop(session_key, None)
        path = self._path(session_key)
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def get_by_id(self, session_key: str, ask_id: str, employee_id: str = "") -> Ask | None:
        """按 id 找。**回传必须走这个，不能靠队列顺序** ——
        队列里可能有三个问题，用户答的是第二个，
        「取队首」会把答案贴到第一个问题上：看起来成功，实际答错了。
        """
        now = time.time()
        for a in self._ensure_loaded(session_key):
            if a.id == ask_id:
                if now - a.created > ASK_TTL:
                    log.info("询问超时作废：%s", a.question[:40])
                    return None
                if str(a.employee_id or "") != str(employee_id or ""):
                    log.warning("询问员工身份不匹配，拒绝回答 ask=%s", ask_id[:40])
                    return None
                return a
        return None

    def remove(self, session_key: str, ask_id: str, employee_id: str = "") -> None:
        """删掉指定 id。**只删一个** —— 就算 id 撞了，
        也不能把整个队列清空（用户其余的问题会静默消失）。"""
        q = self._ensure_loaded(session_key)
        if not q:
            return
        hit = False
        left: list[Ask] = []
        for a in q:
            if (not hit and a.id == ask_id
                    and str(a.employee_id or "") == str(employee_id or "")):
                hit = True
                continue
            left.append(a)
        if left:
            self._items[session_key] = left
        else:
            self._items.pop(session_key, None)
        self._save(session_key)
        if not hit:
            # 找不到就说出来。「以为删掉了」比「没删掉」更危险
            log.warning("要删的询问 %s 不在队列里（可能已超时）", ask_id[:40])

    def count(self) -> int:
        if self.persist_dir is not None:
            try:
                for path in self.persist_dir.glob("*.json"):
                    session_key = ""
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(data, dict):
                            session_key = str(data.get("session_key") or "").strip()
                    except (OSError, ValueError, TypeError):
                        pass
                    # 兼容早期没有 session_key 字段的落盘文件；新文件优先使用
                    # 文件内的原始键，避免把 sender 中被替换的字符误还原。
                    if not session_key:
                        session_key = path.stem.replace("_", ":", 1)
                    if session_key:
                        self._ensure_loaded(session_key)
            except OSError:
                pass
        return sum(len(q) for q in self._items.values())


def _default_persist_dir() -> Path:
    from .config import DATA_DIR

    return DATA_DIR / "询问"


_INBOX = AskInbox(persist_dir=_default_persist_dir())


def get_inbox() -> AskInbox:
    return _INBOX


#: 同毫秒内连着造 id 时递增用。
#:
#: 以前 id 就是 ``time.time()`` 的毫秒串，**同一次回复里的多个询问会拿到
#: 完全相同的 id** —— 那时候 Inbox 只存一个，撞了也看不出来。
#: 改成队列后「按 id 回收」立刻暴露：答第二张卡时会把第一张一起收走，
#: 看起来成功了，用户的第一问就这么没了。
_id_seq = itertools.count()


def new_id() -> str:
    """唯一 id。

    **必须全局唯一，不只是「大概不重复」。**
    id 是回传时对齐「用户答的是哪张卡片」的唯一依据，
    撞id 的后果是答案贴到别的卡片上 —— 而界面显示「已发送」。
    """
    n = next(_id_seq)
    return f"ask_{time.time():.3f}_{n}"


# ------------------------------------------------------------------ 解析


def extract(raw: str) -> list[dict[str, Any]]:
    """从模型输出里抠出所有 <ask> 块。

    只取最外层的 —— 嵌套 JSON 里不该再抠一次。
    返回解析成功的块列表；解析失败的**记日志但不上抛**：
    模型输出格式偶尔跑偏，不能因为这个把整条回复弄丢。
    """
    out: list[dict[str, Any]] = []
    for m in _ASK_BLOCK.finditer(raw or ""):
        blob = m.group(1)
        try:
            data = json.loads(blob)
        except (ValueError, TypeError) as exc:
            # 常见原因：模型在字符串里用了未转义的引号
            log.info("询问块 JSON 解析失败（忽略这一个）：%s", exc)
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def strip(raw: str) -> str:
    """把 <ask> 块从正文里摘掉。

    模型经常一边问一边先讲一段「我准备这么做的理由」——
    那段要留给用户看，所以只摘块本体，不动其它文字。
    """
    return _ASK_BLOCK.sub("", raw or "").strip()


def parse_ask(data: dict[str, Any], session_key: str,
              operation_id: str = "", employee_id: str = "") -> Ask | None:
    """把模型给的 dict 变成 Ask。**校验不过就返回 None** ——

    不能拿半成品去弹窗：选项不足 2 个的「询问」对用户毫无意义，
    还不如让模型自己定。
    """
    q = str(data.get("question") or "").strip()
    if not q:
        log.info("询问缺 question，丢弃")
        return None

    raw_opts = data.get("options")
    opts: list[AskOption] = []
    if isinstance(raw_opts, list):
        for it in raw_opts:
            if isinstance(it, str):
                t = it.strip()
                if t:
                    opts.append(AskOption(t))
            elif isinstance(it, dict):
                t = str(it.get("text") or "").strip()
                if t:
                    opts.append(AskOption(t, str(it.get("hint") or "").strip()))
    # 去重但保序
    seen: set[str] = set()
    uniq: list[AskOption] = []
    for o in opts:
        if o.text not in seen:
            seen.add(o.text)
            uniq.append(o)
    opts = uniq[:MAX_OPTIONS]

    # >> 这是用户明确要求的「保底两个选项」<<
    # 只有一个选项 = 不叫询问，叫确认；而确认是安全模块的活。
    if len(opts) < 2:
        log.info("询问选项不足 2 个（实际 %d），丢弃：%s", len(opts), q[:40])
        return None

    return Ask(
        id=str(data.get("id") or new_id()),
        session_key=session_key,
        question=q,
        options=opts,
        suggest=str(data.get("suggest") or "").strip(),
        reason=str(data.get("reason") or "").strip(),
        operation_id=operation_id,
        employee_id=str(employee_id or "").strip(),
    )


def answer(ask: Ask, picked: str, extra: str = "") -> str:
    """把用户的勾选与补充填进 Ask，返回给模型看的文本。

    picked 不在选项里也接受 —— 用户可能改写了自己的意思，
    那比强行纠正更有用（他大概比模型更清楚自己要什么）。
    """
    ask._picked = picked  # type: ignore[attr-defined]
    ask._extra = (extra or "").strip()  # type: ignore[attr-defined]
    return ask.render()


def describe() -> str:
    """给模型看的使用说明。写进系统提示词。"""
    return (
        "遇到**不确定**的事，不要自己猜。先问，再动手。\n"
        f"在回复正文里追加一个 {_TAG_OPEN}...{_TAG_CLOSE} 块（JSON）：\n"
        '{"question":"要问什么","reason":"为什么问（会影响到什么）",'
        '"options":[{"text":"选项一","hint":"一句话说明"},'
        '{"text":"选项二"}],'
        '"suggest":"你建议选哪个，以及为什么"}\n'
        "规则：\n"
        "- options **至少两个**，最多五个。选项要具体到能直接照做，"
        "别写「方案 A / 方案 B」这种废话。\n"
        "- suggest 必须写。用户多半会采纳你的建议，写清楚理由才有价值。\n"
        "- 问完就停在那儿，等用户回话，**不要接着往下做**。\n"
        "- 正文里可以先说「我需要确认一下 X」，让用户知道你在问什么。\n"
        "- 只是**执行方式**有分歧才问。如果两种做法结果一样，别问，"
        "自己选一个更省事的做 —— 那样会显得没主见。\n"
        "\n"
        "# 以下三种情况也必须问（这才是「不确定」的重点）\n"
        "\n"
        "## 一、任务本身没听懂 —— 最该问的一种\n"
        "用户的话太空（「帮我弄一下」「做那个东西」「整理一下」），"
        "你不知道要做什么、给谁用、做到什么程度。\n"
        "**这时不要挑一个最像的意思开做。** 直接问：\n"
        "- 你要做的是哪件事？（把可能的几件列出来）\n"
        "- 做出来给谁用？\n"
        "- 做到什么程度算完成？\n"
        "宁可问一句，也不能做完一版他不要的东西。\n"
        "判断标准：**你要是做错了，能靠猜补救吗？** "
        "不能猜的东西才问。\n"
        "\n"
        "## 二、要动他的东西，但没说要动哪些\n"
        "「整理一下我的文件」——哪个目录？按什么整理？"
        "「优化下这个项目」——哪部分？优化成什么标准？\n"
        "涉及**删除、覆盖、批量修改**时尤其要问清楚范围。\n"
        "\n"
        "## 三、你需要的信息他没有给，而工具能拿到\n"
        "「屏幕上是什么」「这个文件夹里有什么」——"
        "**别问，直接调工具查。** 问了就是把能自己查的事推给用户。\n"
        "\n"
        "## 什么时候别问\n"
        "别把「不确定」变成推卸。用户已经说清楚的（文件名、目录、"
        "要改成什么样），别反复确认；同一件事别问第二遍。"
        "实在拿不准就**按你的建议做，同时说清你假设了什么** —— "
        "这比停下来等强。"
    )


__all__ = ["Ask", "AskOption", "AskInbox", "get_inbox", "extract", "strip",
           "parse_ask", "answer", "describe", "new_id",
           "ASK_TTL", "MAX_OPTIONS"]