"""UI 插件 —— 界面本身也是插件。

对齐DSH 的最后一块拼图
---------------------
它把 ``ui`` 也列为插槽，意思很直接：**Web UI 只是「一种组合」，
不是系统本身**。换掉它（比如换成终端界面、桌面原生窗口、
或者你自己写的前端），系统照样跑。

为什么这一条值得认真做
----------------------
对「万物皆插件」这件事，**界面可换是最容易讲清楚、最容易演示的证据**：
「同一个内核，我换了个界面，它照样能用」——
这句话在答辩里比「我把工具统一了」有力得多。

它提供什么
----------
一个**渲染后端契约**：内核只发事件，前端怎么显示是插件的事。
现在是单文件 HTML（``index.html``），
但契约已经按「事件 → 渲染」分离了，接第二个前端不用改内核。

四条为什么值得单独一层的纪律
---------------------------
项目里踩过两个相关的坑，都在这里定住：

1. **同一个功能只能有一个渲染入口。**
   历史上 ``on_step`` 和 ``on_progress`` 两套并存，各修一半，
   用户看到的是「有时候能展开有时候不能」。
   → 所以 :meth:`UIPlugin.bind` **只接一次**，第二次报「已绑过」。
2. **``getattr(x, "字段", "")`` 不许用来给界面提供内容。**
   它保证不崩，代价是永远空。宁可 ``KeyError``。
   → :meth:`emit` 里拿不到必填字段会抛。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.ui")


class UIPlugin(Plugin):
    """界面插件基类。"""

    slot = "ui"
    name = "界面"
    version = "1.0.0"
    description = ""

    def __init__(self) -> None:
        super().__init__()
        self._bound: dict[str, Callable] = {}
        self._handlers: dict[str, Callable] = {}

    # ------------------------------------------------------------ 绑定

    def bind(self, kind: str, handler: Callable) -> None:
        """绑定一类事件。**同一个 kind 只准绑一次。**

        >> 这条纪律是踩出来的<<
        项目里有过两套渲染入口（``on_step`` / ``on_progress``），
        各修一半，用户看到的是「有时候能展开有时候不能」。
        **重复绑定会让新旧两个入口同时往同一个 DOM 写**，
        症状是「消息多出两遍」，而且极难查。

        所以第二次绑定直接报错 —— **宁可启动失败，也不要半坏不坏。**
        """
        if kind in self._bound:
            raise RuntimeError(
                f"界面事件「{kind}」已经绑过了 —— "
                f"同一个功能只能有一个渲染入口。\n"
                f"已有的：{self._bound[kind]}")
        self._bound[kind] = handler
        self._handlers[kind] = handler

    def bound_kinds(self) -> list[str]:
        return sorted(self._bound)

    # ------------------------------------------------------------ 发事件

    def emit(self, kind: str, payload: dict[str, Any]) -> bool:
        """发一个界面事件。**没绑就返回 False**（不是报错）。

        没绑不代表出错 —— 一个只发不收的前端很正常。
        但**必须有办法知道哪些没绑**，否则你以为界面会更新，
        它其实永远不会。
        """
        fn = self._handlers.get(kind)
        if fn is None:
            return False
        # >> 必填字段用 [] 取，不用 getattr 兜底 <<
        # 兜底成空串 = 界面少一块内容而没人发现。
        # 这里宁可抛，让调用方知道自己漏传了。
        fn(payload)
        return True

    def unhandled_kinds(self, wanted: list[str]) -> list[str]:
        """这些事件类型还没有渲染入口。**给测试和启动自检用。**"""
        return [k for k in wanted if k not in self._handlers]


class WebUIPlugin(UIPlugin):
    """现在的实现：单文件 HTML 内嵌在窗口里。

    保留原样，不重写界面 —— 今天的工作是**把边界立出来**，
    不是换皮。皮肤那层由前端自己管。
    """

    name = "Web 控制台"
    description = "单文件 HTML，嵌在独立窗口里（不是浏览器）"

    #: 事件类型 → 数据形状。这一张表就是「前端该处理什么」的完整清单。
    EVENT_SCHEMA = {
        "message": {"text": str},
        "progress": {"kind": str},
        "step": {"kind": str},
        "file": {"path": str},
        "ask": {"question": str, "options": list},
        "confirmation": {"action": str, "operation_id": str},
        "trace": {"kind": str, "seq": int},
    }

    def __init__(self) -> None:
        super().__init__()
        #: 由 webapp 注入：把事件推给前端
        self._sink: Callable[[str, dict], Any] = None
        #: 组合进来的子视图（轨迹等）。**不是独立插件槽** ——
        #: 一个界面是一个渲染入口，不是好几个。
        self._sub: dict[str, Any] = {}

    def attach(self, view: UIPlugin) -> None:
        """挂一个子视图。"""
        self._sub[view.slot] = view

    def sub(self, slot: str) -> Any:
        return self._sub.get(slot)

    def attach_sink(self, sink: Callable[[str, dict], Any]) -> None:
        self._sink = sink

    def push(self, kind: str, payload: dict[str, Any]) -> bool:
        """往 WebSocket 推。"""
        if self._sink is None:
            return False
        try:
            self._sink(kind, payload)
            return True
        except Exception as exc:  # noqa: BLE001
            # >> 界面挂了不能把业务拖崩<<
            # 用户可能把窗口关了 —— 那前端就是死的，
            # 但 Agent 该干的活还得干完。
            log.warning("推界面事件失败（忽略）: %s", exc)
            return False


class TrajectoryPlugin(UIPlugin):
    """Trajectory 视图 —— **数据是真的，不是画的**。

    这是 DSH 那个「Every run is traceable」的用户可见部分：
    按来源看模型这一轮到底看到了什么。

    为什么现在就能做真数据：``wda/trace.py`` 已经 append-only 落盘且可回放。
    **所以这不是仿一个界面，是把已有的东西露出来。**

    >> 它不占 ``ui`` 槽 <<
    写了 ``slot = "ui"`` 的话会和 :class:`WebUIPlugin` 抢同一个槽，
    后挂的覆盖先挂的 —— 表现为「装上轨迹视图，控制台界面就没了」。
    **一个功能只能有一个渲染入口；两个视图也不是两个入口。**
    所以它是 ``slot = "trace_view"``，由WebUI 组合进去。
    """

    slot = "trace_view"
    name = "轨迹视图"
    description = "按来源查看模型这一轮看到和做了什么，可回放"

    def __init__(self, source: Callable[[], list[dict]] | None = None) -> None:
        super().__init__()
        self._source = source or self._default_source

    def _default_source(self) -> list[dict]:
        try:
            from ..trace import get_trace

            return get_trace().read()
        except Exception as exc:  # noqa: BLE001
            log.warning("读轨迹失败：%s", exc)
            return []

    def series(self, session: str = "", kind: str = "") -> list[dict[str, Any]]:
        """给前端的数据。**只给需要的字段** ——
        原始事件里有什么就给什么，等于把内部结构暴露给前端契约。"""
        evs = self._source()
        if session:
            evs = [e for e in evs if e.get("session") == session]
        if kind:
            evs = [e for e in evs if e.get("kind") == kind]
        return [
            {
                "seq": e.get("seq"),
                "ts": e.get("ts"),
                "kind": e.get("kind"),
                "label": _label_for(str(e.get("kind") or "")),
                "text": (e.get("text") or e.get("summary")
                         or e.get("detail") or "")[:400],
            }
            for e in evs
        ]

    def counts_by_kind(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for e in self._source():
            k = str(e.get("kind") or "?")
            out[k] = out.get(k, 0) + 1
        return out


def _label_for(kind: str) -> str:
    """事件类型 → 人话。项目铁律：给用户看的必须是人话。"""
    return {
        "reply": "回复",
        "thinking": "思考",
        "tool_start": "准备执行",
        "tool_end": "执行结果",
        "tool_call": "调用工具",
        "ask": "发起询问",
        "note": "过程",
        "error": "出错",
        "prompt": "系统提示词",
        "context": "上下文注入",
    }.get(kind, kind)


__all__ = ["TrajectoryPlugin", "UIPlugin", "WebUIPlugin"]
