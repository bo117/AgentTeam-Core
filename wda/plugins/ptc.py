"""PTC 插件 —— 程序化工具调用（Programmatic Tool Calling）。

对标 DSH 的 Code 模式。它的官方说法：

> PTC 模式支持程序化工具调用（Programmatic Tool Calling），
> 由模型生成的一段代码来组合多轮工具调用。

为什么它重要
------------
普通模式（ReAct 那种）是：**想 → 调一个工具 → 看结果 → 再想 → 再调**。
每一轮都是一次模型往返。

PTC 是：**模型一次生成一段代码，那段代码里连续调多个工具**。

10 个工具的活：
- 普通模式：10 次模型往返（每次都要把前面所有结果重新发回去）
- PTC：1 次往返 + 一次本地执行

上下文省得不是一点 —— 每次往返都要重发历史，
10 轮就是 10 次累积。**这才是它真正省的东西。**

代价与边界
----------
- 生成的代码要能执行 → **这是新的执行面**，所以：
  - 只允许调**已授权的工具**，不能 import 任意模块
  - 有步数上限（一个死循环能烧掉整个预算）
  - 超时必须有
- **失败要说清**。「代码跑不通」和「工具不可用」是两回事，
  而用户看到的往往只是「任务失败」。

安全判据
--------
生成的代码里允许出现的东西，白名单化：
- ``await tool("名字", {...})`` —— 唯一能产生副作用的入口
- 基本控制流、赋值、列表推导
- **不允许**：import、open、eval/exec、subprocess、__import__

这不是沙箱，是**减面**。真正的防线仍然是安全闸门 ——
``tool()`` 里调用的每个动作照样过闸门。
"""

from __future__ import annotations

import ast
import asyncio
import time
from typing import Any, Callable

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.ptc")

#: PTC 代码里**唯一**能对外做事的入口。
_TOOL_FN = "tool"

#: 允许用到的内置名。别的一律不放行 —— 用到了就是缺依赖。
_ALLOWED_NAMES = {
    _TOOL_FN, "print", "len", "range", "enumerate", "zip", "sorted",
    "sum", "min", "max", "abs", "round", "any", "all", "str", "int",
    "float", "bool", "list", "dict", "set", "tuple", "reversed",
}

#: 注入到执行环境里的**纯计算**内置函数。
#: 刻意不给 ``input`` / ``open`` / ``eval`` —— 它们不纯。
_PURE_BUILTINS = (
    "len", "range", "enumerate", "zip", "sorted", "sum", "min", "max",
    "abs", "round", "any", "all", "str", "int", "float", "bool",
    "list", "dict", "set", "tuple", "reversed", "print", "map", "filter",
)

#: >> 明确禁掉的<<
#: 这些即使能 import 也不能用 —— 它们是绕过 ``tool()`` 的后门。
_FORBIDDEN = {
    "import", "__import__", "exec", "eval", "compile", "open",
    "globals", "locals", "vars", "getattr", "setattr", "delattr",
    "input", "breakpoint", "exit", "quit", "help",
}

#: 允许的**方法**调用。
#:
#: >> 为什么方法也要白名单<<
#: 第一版只查了「函数名」，结果 ``os.system("ls")`` 放过去了 ——
#: 因为 ``os`` 只是个普通 Name，不在禁列表里。
#: 而 ``os`` 能读文件、起进程、删东西。
#: **黑名单永远漏，白名单才靠得住。**
#:
#: 留下的都是「拿到值算一算」的，不碰外部：
_ALLOWED_METHODS = {
    "append", "extend", "insert", "pop", "remove", "clear", "sort",
    "reverse", "copy", "items", "keys", "values", "get", "startswith",
    "endswith", "strip", "lstrip", "rstrip", "split", "join", "replace",
    "upper", "lower", "format", "count", "index", "find", "isalnum",
    "isdigit", "read", "splitlines",
}


class PTCPlugin(Plugin):
    """程序化工具调用：模型写一段代码，一次跑完多个工具。"""

    slot = "loop"
    name = "PTC 程序化调用"
    version = "1.0.0"
    description = "模型生成一段代码组合多轮工具调用，省掉中间往返"

    def __init__(self, max_steps: int = 30,
                 timeout: float = 120.0) -> None:
        super().__init__()
        #: >> 步数上限必须有<<
        #: 一个 ``while True`` 能烧掉整个 token 预算，
        #: 而用户只会看到「它好像转了很久」。
        self.max_steps = max_steps
        self.timeout = timeout
        #: 由 app 绑：tool 名 -> 真正的执行入口
        self._exec: Callable[[str, dict], Any] = None
        self._model: Any = None

    def bind(self, model: Any, executor: Callable[[str, dict], Any]) -> None:
        """接上模型和工具执行。**由 app 在启动时绑。**"""
        self._model = model
        self._exec = executor

    # ------------------------------------------------------------ 静态检查

    def check(self, code: str) -> tuple[bool, str]:
        """跑之前先看一遍。**返回 ``(能不能跑, 为什么不能)``。

        >> 每条禁理由都要说清能怎么改<<
        只说「不能用 import」模型会换个写法再试；
        告诉它「只能用 tool()」，它立刻知道往哪走。
        """
        try:
            tree = ast.parse(code)
        except SyntaxError as exc:
            # >> 语法错要说清是第几行<<
            # 「代码跑不通」是最没用的报错 —— 模型不知道改哪儿。
            # 顺带判一下是不是「死循环写错了位置」：
            # `while True:` 放在顶层本来就是语法错，
            # 而模型经常这么写（它以为能直接写循环）。
            hint = ""
            src = (code or "").strip()
            if src.startswith("while") or "\nwhile " in src:
                hint = ("注意：`while` 不能直接写在最外层 —— "
                        "把它放进函数或for 里，或者用固定次数的循环。")
            return False, (f"代码语法不对：第 {exc.lineno} 行 {exc.msg}"
                           + (f"（{hint}）" if hint else ""))
        if not tree.body:
            return False, "代码是空的。"

        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                return False, ("代码里有 import —— 这里只能用 `tool()` 调工具，"
                               "不能自己 import 模块。改写成 `await tool(...)`。")
            if isinstance(node, (ast.While,)):
                return False, ("代码里有 while 循环 —— 改成 `for` 或固定次数。"
                               "死循环能烧掉全部预算，所以这里不放它过。")
            if isinstance(node, ast.Name) and node.id in _FORBIDDEN:
                return False, (f"不能用 `{node.id}` —— "
                               f"它能绕过工具授权。要调工具就用 `tool()`。")
            if isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN:
                return False, (f"不能用 `{node.attr}` —— "
                               f"它能绕过工具授权。要调工具就用 `tool()`。")
            #>> 任何「没在白名单里的名字」都拦<<
            # 第一版漏了 `os.system(...)`：因为 `os` 只是个普通 Name，
            # 不在 _FORBIDDEN 里，就被放过去了。
            # 而 `os` 同样能读文件、起进程 —— **白名单才是判据，
            # 黑名单永远漏**。
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                fn = node.func.id
                if fn not in _ALLOWED_NAMES and fn not in _FORBIDDEN:
                    return False, (
                        f"代码里调了 `{fn}()` —— 这里只能用 `tool()` "
                        f"和这几个纯计算内置函数。"
                        f"可用的：{'、'.join(sorted(_ALLOWED_NAMES))}")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                #>> 方法调用也要过白名单<<
                # `os.system()` / `subprocess.run()` 都是属性调用，
                # 只看函数名会漏。属性名不在白名单就拦。
                attr = node.func.attr
                if attr not in _ALLOWED_METHODS:
                    return False, (
                        f"代码里调了 `.{attr}()` —— "
                        f"这里只允许这几个纯计算方法："
                        f"{'、'.join(sorted(_ALLOWED_METHODS))}")
        return True, ""

    # ------------------------------------------------------------ 执行

    async def run(self, code: str) -> dict[str, Any]:
        """检查 → 执行 → 返回每步结果。"""
        ok, why = self.check(code)
        if not ok:
            return {"ok": False, "why": why, "steps": []}

        if self._exec is None or self._model is None:
            return {"ok": False, "steps": [],
                    "why": "还没接上工具执行入口（PTC 不能空跑）。"}

        # >> 内置函数要从真源头取<<
        # 第一版写的是 `getattr(__builtins__, k, None)`，
        # 结果拿到一堆 None —— **在模块里 __builtins__ 可能是 dict 而不是模块**，
        # getattr 于是什么都取不到。跑起来第一句就
        # `TypeError: 'NoneType' object is not callable`。
        import builtins as _bi

        env = {
            _TOOL_FN: self._call_tool,
            "__builtins__": {k: getattr(_bi, k) for k in _PURE_BUILTINS
                             if hasattr(_bi, k)},
        }
        steps: list[dict[str, Any]] = []
        t0 = time.perf_counter()

        async def _watchdog():
            await asyncio.sleep(self.timeout)
            raise TimeoutError

        try:
            coro = _exec_code(code, env, steps, self.max_steps)
            wd = asyncio.create_task(_watchdog())
            try:
                await asyncio.wait_for(coro, timeout=self.timeout + 1)
            finally:
                wd.cancel()
        except asyncio.TimeoutError:
            return {"ok": False, "steps": steps,
                    "why": f"超过 {self.timeout:.0f} 秒，已中止。"}
        except TimeoutError:
            return {"ok": False, "steps": steps,
                    "why": f"代码里可能有死循环，超过 {self.timeout:.0f} 秒已中止。"}
        except Exception as exc:  # noqa: BLE001
            # >> 「代码跑不通」要说清是代码的错还是工具的错 <<
            log.error("PTC 执行失败：%s", exc, exc_info=True)
            return {"ok": False, "steps": steps,
                    "why": f"代码执行到一半报错：{type(exc).__name__}: {exc}",
                    "at_step": len(steps)}
        finally:
            log.info("PTC 执行完毕：%d 步，%.1f 秒",
                     len(steps), time.perf_counter() - t0)

        if not steps:
            return {"ok": False, "steps": steps,
                    "why": "代码跑完了，但一次工具都没调用 —— "
                           "那它没干活。"}
        return {"ok": True, "steps": steps,
                "why": f"完成 {len(steps)} 步，"
                       f"{time.perf_counter() - t0:.1f} 秒。"}

    async def _call_tool(self, name: str, args: dict | None = None) -> Any:
        """代码里唯一能对外做事的入口。**每个动作照样过安全闸门。**"""
        steps = _CURRENT_STEPS.get()
        if steps is not None:
            if len(steps) >= self.max_steps:
                raise RuntimeError(
                    f"超过 {self.max_steps} 步上限 —— "
                    "把活拆小一点，或者一次做少几个。")
            steps.append({"tool": name, "args": args or {}, "t": time.time()})
        r = self._exec(str(name), dict(args or {}))
        if asyncio.iscoroutine(r):
            r = await r
        return r


#: >> 当前正在跑的那次调用的步骤列表 <<
#: 用 ContextVar 而不是实例属性 ——
#: 实例属性在并发跑多个 PTC 时会互相覆盖，
#: 而**结果会串到别人的任务上**，那是很难查的一类错。
import contextvars  # noqa: E402

_CURRENT_STEPS: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "ptc_steps", default=None)


async def _exec_code(code: str, env: dict, steps: list, max_steps: int) -> Any:
    """跑这段代码。**await 支持是 PTC 的前提** —— 工具都是异步的。

    >> globals 必须是 env，否则 ``tool`` 在函数体里找不到<<
    第一版写成 ``exec(compiled, ns)`` —— 也就是 globals 是空dict，
    于是代码里那个 `async def __ptc__()` 里 ``await tool(...)``
    直接 ``NameError: name 'tool' is not defined``。
    而外面那层 try/except 把它当成「代码跑不通」报给了用户，
    **看起来像模型写错了，其实是我没把环境传进去。**
    """
    tok = _CURRENT_STEPS.set(steps)
    try:
        # globals 和 locals 用同一个 dict —— 这样函数体能看见闭包里的 tool()
        # >> 每次跑都包一层 async：代码里可以写 await <<
        # 这是 PTC 相对「生成一段同步脚本」的关键区别 ——
        # 工具调用本来就是异步的，同步脚本做不到。
        wrapped = "async def __ptc__():\n" + "\n".join(
            "    " + ln for ln in code.splitlines())
        ns: dict[str, Any] = dict(env)
        exec(compile(wrapped, "<ptc>", "exec"), ns, ns)   # noqa: S102 -已静态查过
        return await ns["__ptc__"]()
    finally:
        _CURRENT_STEPS.reset(tok)


class CodeModePlugin(PTCPlugin):
    """别名 —— 对齐 DSH 那个模式的官方叫法。

    界面和配置里写 ``ptc``，文档里叫「PTC 模式」/「Code 模式」，
    这个类只是让两种叫法指向同一个东西。
    """

    name = "Code 模式"
    description = "同 PTC：模型写一段代码组合工具调用"


__all__ = ["CodeModePlugin", "PTCPlugin"]
