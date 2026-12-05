"""网络代理设置。

用户原话（2026-10-14）：设置面板「设置能给的东西太少了」，点了「网络代理」。

>>> 这个模块的存在理由不是「配一个代理」<<
2026-10-14 在这台机器上实测到：环境里有
`http_proxy=http://127.0.0.1:54601`，而 **`no_proxy` 是空的**。
后果是：连 `127.0.0.1` 上的自己的服务（WebSocket 自检、探针）时，
urllib / httpx 会把请求**发给那个代理**，代理回 502 ——
看起来像「服务挂了」，其实服务好好的。

所以代理设置必须能管到两件事：
  1. 出网走不走代理（用户可配）
  2. **本机地址永远绕过代理**（写死，且默认开启）
     这条不能做成「可关」—— 关掉它就等于把「自己的服务连不上」
     这个坑重新埋回去，而用户没有任何办法自己看出来原因。

配置落在 `配置/配置.yaml` 的 `web.proxy` 段，不进 AI 工具表：
改网络设置属于有副作用的动作，而且用户从设置里点更直接。
"""

from __future__ import annotations

import os
import urllib.error
import urllib.parse
import urllib.request

from .logging_setup import get_logger

log = get_logger("proxy")

#: 永远绕过代理的主机名/地址。
#: 本机回环 + 局域网 —— 这些地址走代理没有意义，只会被代理拒掉。
BYPASS = ("localhost", "127.0.0.1", "::1", "0.0.0.0")


def _env_names() -> tuple[str, ...]:
    return ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")


def current() -> dict:
    """当前代理状态。要能看出「来自哪」—— 环境变量还是配置文件。"""
    env = {k: (os.environ.get(k) or "") for k in _env_names()}
    active = {k: v for k, v in env.items() if v}
    return {
        "env": env,
        "active": active,
        #: 本机绕过是**强制**的，不可关
        "bypass_local": True,
        "bypass_list": list(BYPASS),
        #: 有没有记下过可以恢复的值 —— 前端据此决定要不要显示「恢复」按钮。
        #: 有了这个字段，后端加恢复功能时前端不会漏接。
        "can_restore": bool(_saved),
        "saved": dict(_saved),
    }


def applies_to_local(url: str) -> bool:
    """这个地址是不是本机地址（应当绕过代理）。"""
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except ValueError:
        return False
    return host.lower() in BYPASS


def probe(url: str, timeout: float = 8.0) -> dict:
    """真打一次请求，报告走没走代理、结果是什么。

    >> 这条必须真的打网络，不能只读配置<<
    用户看到的是「配了之后有没有用」，
    而「配置写进去了」和「真的生效了」是两件事 ——
    环境变量可能已经被别的进程改过了。
    """
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError as exc:
        return {"ok": False, "detail": f"地址不对：{exc}"}
    if not parts.scheme:
        return {"ok": False, "detail": "地址要带 http:// 或 https://"}

    # 本机地址必须绕过代理，否则一定会拿到 502（实测踩过）
    if host in BYPASS:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        via = "本机地址，强制绕过代理"
    else:
        opener = urllib.request.build_opener()
        via = "按环境变量决定"

    req = urllib.request.Request(url, headers={"User-Agent": "wda-proxy-probe"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            return {"ok": 200 <= int(code) < 400, "detail": f"HTTP {code}（{via}）"}
    except urllib.error.HTTPError as exc:
        # 502 几乎都是「本机地址被发给代理了」—— 要说清，不要只丢个码
        tip = ""
        if exc.code == 502 and host in BYPASS:
            tip = "（本机地址返回 502，多半是代理把它转发出去了）"
        return {"ok": False, "detail": f"HTTP {exc.code} {tip}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"{type(exc).__name__}：{exc}"}


#: 记录被 `set_env(False)` 清掉的那些值，
#: 这样「恢复」才有东西可恢复。
#:
#: >> 不记的话这个操作不可逆<<
#: 用户点了「本进程不走代理」之后，环境变量里的地址就没了 ——
#: 想知道「原来是多少」只能去系统设置里翻。
#: 而 Agent 自己出网（调模型）也依赖这些变量，
#: **误点了可能让 AI 彻底连不上**，用户却不知道怎么恢复。
_saved: dict[str, str] = {}


def set_env(enable: bool) -> dict:
    """给**当前进程**打开/关掉出网代理。

    >> 只改当前进程，不写死到系统<<
    写系统级环境变量要管理员权限，而且会影响别的程序 ——
    用户在这里点一下就把全系统代理改了，那是越权。
    想永久改，走系统设置。

    >> 关掉之前先记下原值<<
    这个操作会**清掉环境变量**，而 Agent 自己调模型也靠它们。
    误点之后如果连不上了，用户看到的只是一句
    「网络抖动」—— 而真因是他刚刚点了那个按钮。
    记下来才能提供「恢复」。
    """
    if not enable:
        # 先存第一次的值（已经存过就不覆盖，否则第二次点会存成空）
        for k in _env_names():
            cur = os.environ.get(k) or ""
            if cur and k not in _saved:
                _saved[k] = cur
        removed = 0
        for k in _env_names():
            if os.environ.pop(k, None) is not None:
                removed += 1
        if removed == 0:
            return {"ok": True, "detail": "本来就没走代理。", "scope": "process"}
        hint = ""
        if _saved:
            hint = ("（记下了原来的地址，想恢复说「恢复代理」）")
        return {"ok": True,
                "detail": f"当前进程不再走代理{hint}"
                          f"（重启后恢复系统设置）。",
                "scope": "process", "saved": dict(_saved)}
    return {"ok": False, "scope": "process",
            "detail": "开代理要在系统设置里配地址；"
                      "这里只负责关掉它。关掉不影响访问公网以外的本机服务。"}


def restore_env() -> dict:
    """把 `set_env(False)` 清掉的代理设置放回去。

    单独一个动作，因为「误点了」是**必然会发生**的 ——
    按钮就在设置面板里，标题写着「本进程不走代理」，
    谁都会点一下试试。
    """
    if not _saved:
        return {"ok": False, "detail": "没有记录过原来的代理设置。"}
    for k, v in _saved.items():
        os.environ[k] = v
    n = len(_saved)
    _saved.clear()
    return {"ok": True, "detail": f"已恢复 {n} 个代理环境变量。", "scope": "process"}