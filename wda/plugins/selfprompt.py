"""主 Agent 的「自定守则」—— 它自己写、下一轮生效的那段隐藏提示词。

用户 2026-11-22 的原话：
    「负责和我们对话的主 Agent 也应该有自己设计提示词的能力。
      无论用户发什么对话，我们自己也要给自己安排一整套系统提示词，
      所以我们无论跟谁对话都有一套自己隐藏的系统提示词。」

这里落地的是**最小可用**的那一半：
主 Agent 可以把「这轮对话该怎么干」写成一份守则存下来，
下一轮开始前无条件拼进系统提示词（不是等用户问才召回）。

边界：
· 最多 2000 字。写成长篇人格设定只会把真正的安全规则挤出注意力。
· 只对**主对话**生效。员工会话（子 Agent）读不到、也写不了 ——
  否则一个子任务能给自己改规则，等于提权。
· 它**不能覆盖安全规则与工具闸门**。注入时会带一句「冲突时以安全规则为准」，
  这句话不写进文件，写在注入处，改文件改不掉。
· 写文件走原子替换；文件坏了当没有，不阻塞对话。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from ..config import PROFILE_DIR
from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.selfprompt")

RULES_FILE = PROFILE_DIR / "主Agent守则.md"
MAX_CHARS = 2000

_HEADER = "## 你给自己定的守则（上一轮你亲手写的）\n\n"
_FOOT = ("\n\n> 这段是你自己写的，不是用户档案。它不能覆盖上面的安全规则与工具闸门；"
         "冲突时以安全规则为准。")


def read_rules() -> str:
    """读守则。**任何异常都返回空串** —— 文件坏了不能拖垮对话。"""
    try:
        text = RULES_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except Exception as exc:  # noqa: BLE001
        log.warning("自定守则读不出来：%s", type(exc).__name__)
        return ""
    return text[:MAX_CHARS]


def render_block() -> str:
    text = read_rules()
    return (_HEADER + text + _FOOT) if text else ""


def write_rules(text: str) -> tuple[bool, str]:
    value = str(text or "").strip()
    if not value:
        return False, "内容是空的。要清掉就用 self.clear_rules。"
    if len(value) > MAX_CHARS:
        return False, (f"太长了（{len(value)} 字，上限 {MAX_CHARS}）。"
                       "守则不是人格设定，只写这轮该守的几条。")
    try:
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = RULES_FILE.with_suffix(".md.tmp")
        tmp.write_text(value + "\n", encoding="utf-8")
        os.replace(tmp, RULES_FILE)
    except Exception as exc:  # noqa: BLE001
        log.warning("自定守则写不进去：%s", type(exc).__name__)
        return False, f"写不进 {RULES_FILE}（磁盘权限？）。"
    log.info("主 Agent 更新了自定守则（%d 字）", len(value))
    return True, f"已保存（{len(value)} 字），下一轮开始生效。"


class SelfPromptPlugin(Plugin):
    """读写「主 Agent 自己的守则」。"""

    slot = "tool"
    name = "自定守则"
    version = "1.0.0"
    description = "主 Agent 给自己写一段每轮生效的隐藏守则"

    def tools(self) -> list[dict[str, Any]]:
        return [
            {"name": "self.rules", "label": "看自定守则",
             "desc": "读你上一轮给自己写的那段守则", "props": {}, "required": []},
            {"name": "self.set_rules", "label": "改自定守则",
             "desc": ("把守则整段换成新内容（最多 2000 字）。"
                      "只写「这几轮该守什么」，不要写人格或安全规则 —— "
                      "那些改这里也盖不掉"),
             "props": {"text": {"type": "string", "description": "新的守则正文"}},
             "required": ["text"]},
            {"name": "self.clear_rules", "label": "清掉自定守则",
             "desc": "恢复成没有自定守则的状态", "props": {}, "required": []},
        ]

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        if name == "self.rules":
            text = await asyncio.to_thread(read_rules)
            return True, (text if text else "还没写过守则。要写就用 self.set_rules。")
        if name == "self.set_rules":
            return await asyncio.to_thread(write_rules, str(args.get("text") or ""))
        if name == "self.clear_rules":
            try:
                await asyncio.to_thread(RULES_FILE.unlink)
            except FileNotFoundError:
                return True, "本来就没有守则。"
            except Exception as exc:  # noqa: BLE001
                return False, f"删不掉：{type(exc).__name__}。"
            return True, "已清掉。下一轮起不再带你写的守则。"
        return False, f"没有名为 {name} 的自定守则工具。"


__all__ = ["RULES_FILE", "SelfPromptPlugin", "read_rules", "render_block", "write_rules"]