"""模型插件 —— 把「用哪个模型」从内核里拆出来。

改造前
------
``wda/ai/client.py`` 里有一个全局单例 ``_client``，
``get_ai()`` 直接返回它。想换一个模型客户端？那叫 ``reset_ai()``，
而它是**全局的**——一个连接器换个模型，整进程都得跟着变。

改造后
------
模型是一个**槽**。挂上哪个就用哪个，换的时候只卸这一个插件。

    await kernel.mount(ModelPlugin())        # 用配置里的默认端点
    await kernel.mount(OpenAICompatPlugin(base_url=..., model=...))

别的插件只写 ``kernel.require("model")``，**不关心底下是哪一家**。
所以「加一个新模型服务商」=写一个插件，不是改内核。

这不是为了好看
--------------
DeepSeek 那份原话是「Model + Harness = Agent」，模型是可替换的槽。
而对比赛更直接的一点是：**能在界面上一键换模型、换完立刻能用**，
这件事本身就是「万物皆插件」最好的演示 ——
因为它证明的不只是「工具能换」，而是**连大脑都能换而系统不塌**。
"""

from __future__ import annotations

from typing import Any

from ..kernel import Plugin, get_kernel
from ..logging_setup import get_logger

log = get_logger("plugin.model")


class ModelPlugin(Plugin):
    """走配置里那套（DeepSeek / 商汤 / 任意 OpenAI 兼容端点）。

    **注意它薄得像一张纸** —— 真正的活都在 ``AIClient`` 里。
    这里只负责「挂上去能拿到」和「卸载时干净」。

    为什么还保留一层薄插件，而不是让内核直接持有 AIClient：
    因为它是**可替换的第一个例子**。要写自己的模型客户端，
    照着这个类的接口实现 ``chat()`` 就行，别的什么都不用碰。
    """

    slot = "model"
    name = "内置模型"
    version = "1.0.0"
    description = "走配置里的 OpenAI 兼容端点（DeepSeek / 商汤 / 自定义）"

    def __init__(self) -> None:
        super().__init__()
        self._client: Any = None
        self._own_cache = True

    async def setup(self, kernel) -> None:
        from ..ai import get_ai

        self._client = get_ai()
        # -> 我们借的是全局单例，不归我们管 <<
        # 记下来：卸载时**不能** reset 它，否则别人（其他插件、
        # 定时任务）正在用的引用就悬空了。
        self._own_cache = False
        log.info("模型就绪：%s", self.describe())

    async def teardown(self) -> None:
        # 不 reset 全局单例 —— 见上面那句注释。
        # 这条写在这里是为了让「为什么不做」有个明确记录，
        # 而不是留给下一个人猜。
        self._client = None
        log.info("模型插件已卸载")

    # ------------------------------------------------------------ 接口

    async def chat(self, messages: list[dict], **kw: Any):
        if self._client is None:
            raise RuntimeError("模型插件还没 setup，或者已经被卸载了")
        return await self._client.chat(messages, **kw)

    def ready(self) -> bool:
        c = self._client
        return bool(c is not None and getattr(c, "endpoint", None)
                    and c.endpoint.ready)

    def describe(self) -> str:
        c = self._client
        if c is None:
            return "未初始化"
        try:
            ep = c.endpoint
            return f"{ep.provider_label} · {getattr(c, 'model', '')}".strip(" ·")
        except Exception:  # noqa: BLE001
            # >> 描述失败不该让整个清单挂掉<<
            # 插件清单是一次性拼出来的，一个插件的 to_dict 抛异常
            # 会让整个界面少一块内容，而用户以为功能本来就没有。
            return "（信息读不出来）"


class OpenAICompatPlugin(ModelPlugin):
    """任意 OpenAI 兼容端点，**不碰全局配置**。

    用途：Creator 模式里试「换一个模型会怎样」——
    装一个这个，别的插件一行不改就用上了新模型；
    卸掉它，主配置那个模型又回来了。
    """

    name = "OpenAI 兼容端点"
    description = "临时换一个端点试效果，不改全局配置"

    def __init__(self, base_url: str, model: str,
                 api_key: str = "", **kw: Any) -> None:
        super().__init__()
        self._base_url = base_url
        self._model = model
        self._api_key = api_key
        self._extra = kw

    async def setup(self, kernel) -> None:
        from ..ai.client import AIClient

        self._client = AIClient()
        # 逐个改：这个实例归我们，可以随便改
        self._client.endpoint.base_url = self._base_url
        self._client.endpoint.api_key = self._api_key
        self._client.model = self._model
        for k, v in self._extra.items():
            setattr(self._client, k, v)
        # 挂到全局（老代码还在用它）
        from ..ai import client as _c

        _c._client = self._client
        self._own_cache = True
        log.info("临时模型端点：%s (%s)", self._model, self._base_url)

    async def teardown(self) -> None:
        if self._own_cache:
            from ..ai import client as _c
            from ..ai import reset_ai

            # -> 只在我们确实改过全局时才复原<<
            # 卸掉这个插件应该让上一个模型回来，而不是让所有人无模型可用。
            reset_ai()
        self._client = None


class OfflineModelPlugin(ModelPlugin):
    """不联网。用来测本机逻辑，也用来在没有 Key 时先逛界面。"""

    name = "离线"
    description = "不联网，只回一句占位话 —— 用于调试界面"

    async def setup(self, kernel) -> None:
        from ..ai.client import _OfflineBrain

        self._client = _OfflineBrain()

    def ready(self) -> bool:
        return True

    def describe(self) -> str:
        return "离线（不联网）"


def get_model() -> Any:
    """给还在用老方式的代码一个过渡口。

    >> 为什么留这个<<
    项目里有 50 多处 ``get_ai()``。一次全改成 ``kernel.require("model")``
    动静太大，而**渐进迁移**的风险更小：
    新写的代码走内核，老代码继续走 ``get_ai()``（它背后已经是插件了）。

    等哪天老代码清干净了，把这个函数删掉。
    """
    k = get_kernel()
    p = k.get("model")
    if p is not None and getattr(p, "_client", None) is not None:
        return p._client
    from ..ai import get_ai

    return get_ai()


__all__ = ["ModelPlugin", "OfflineModelPlugin", "OpenAICompatPlugin", "get_model"]
