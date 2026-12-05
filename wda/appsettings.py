"""系统级设置项：开机自启、链接打开方式、网络代理。

用户原话（2026-10-14）：设置面板「设置能给的东西太少了」，
点名要「链接打开方式」「开机自动启动」「网络代理」三项。

**这一层为什么不直接调 desktop_ops**：

`desktop_ops.open_app` 是给 AI 调的，参数是自然语言（「用 Edge 打开」），
返回值是给人看的一句话。设置面板要的是**结构化状态**
——「本机装了哪些浏览器」「当前选的是哪个」「能不能改」。
所以这里复用它的浏览器探测，但**不复用它的动作**：
打开链接是有副作用的动作（会真的弹出浏览器），
设置面板不该一改就弹浏览器。

三个子模块各自独立：
- `autostart.py`  开机自启（注册表 Run 项）
- `netproxy.py`  网络代理
- `linkopen.py`  本文件，链接打开方式
"""

from __future__ import annotations

from .logging_setup import get_logger

log = get_logger("appsettings")

#: 链接打开方式的可选值。
#: `system` = 用 Windows 默认浏览器（webbrowser 模块自己找）。
#: 固定某款浏览器 = 每次都开那个，不受默认设置影响。
LINK_MODES = ("system", "msedge.exe", "chrome.exe", "firefox.exe")

_MODE_LABEL = {
    "system": "系统默认浏览器",
    "msedge.exe": "Microsoft Edge",
    "chrome.exe": "Chrome",
    "firefox.exe": "Firefox",
}


def link_options() -> dict:
    """链接打开方式：可选项 + 本机已装哪些。

    「已装」是真的探测过的（复用 `resolve_browser`），
    不是抄一张写死的列表 —— 写死的列表在没装 Chrome 的机器上
    会显示 Chrome，用户点了才发现用不了。
    """
    from .modes.system import desktop_ops

    _, installed, _ = desktop_ops.resolve_browser()
    opts = [{"id": "system", "label": _MODE_LABEL["system"], "installed": True}]
    for m in LINK_MODES[1:]:
        opts.append({
            "id": m,
            "label": _MODE_LABEL.get(m, m),
            "installed": m.replace(".exe", "") in installed,
        })
    return {"options": opts, "installed": installed}


def link_current(prefer: str = "") -> dict:
    """当前是哪种，以及它现在还能不能用。"""
    from .modes.system import desktop_ops

    prefer = (prefer or "").strip()
    mode = prefer or "system"
    info = {"mode": mode, "label": _MODE_LABEL.get(mode, mode), "usable": True,
            "note": ""}
    if mode == "system":
        info["note"] = "跟随 Windows 的默认浏览器设置。"
        return info
    path, _installed, hit = desktop_ops.resolve_browser(mode)
    if not hit:
        # >> 不能静默退回默认浏览器<<
        # 用户选了 Chrome 但没装 —— 默默用 Edge 顶上，
        # 他会以为在用 Chrome。宁可明确说「这台机器上没有」。
        info["usable"] = False
        info["note"] = f"这台机器上没有装 {_MODE_LABEL.get(mode, mode)}。"
    else:
        info["path"] = path
    return info


def open_url(url: str, prefer: str = "") -> dict:
    """按设定的方式打开一个网址。

    **只接受 http/https** —— 这条接口会打开浏览器窗口，
    放行 `file://` 或自定义协议等于给了个「点一下就执行」的口子。
    """
    from .modes.system import desktop_ops

    u = (url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        return {"ok": False, "detail": "只支持 http / https 网址。"}
    try:
        path, _installed, hit = desktop_ops.resolve_browser(prefer)
        if prefer and prefer != "system" and not hit:
            return {"ok": False,
                    "detail": f"没装 {_MODE_LABEL.get(prefer, prefer)}，"
                              f"可以在设置里换成别的。"}
        # >> 必须看open_app 的结果 <<
        # 原来我调完就 return ok=True —— 于是**不管成功失败
        # 都告诉用户「已打开」**。
        # 失败的样子是：Edge 已经卸载了、路径不对、
        # 或者 startfile 抛了东西。用户看到「已打开」，
        # 屏幕上什么都没有，他会以为是浏览器自己慢。
        r = desktop_ops.open_app(u, [path] if path else None)
        if not getattr(r, "ok", False):
            return {"ok": False,
                    "detail": getattr(r, "text", "") or f"打不开：{u}"}
        return {"ok": True, "detail": getattr(r, "text", "") or f"已打开 {u}"}
    except Exception as exc:  # noqa: BLE001
        log.error("打开链接失败", exc_info=True)
        return {"ok": False, "detail": f"打不开：{exc}"}


def snapshot(link_open: str = "") -> dict:
    """设置面板一次拿全 —— 别分三个接口来回问。"""
    from . import autostart, netproxy

    return {
        "autostart": autostart.detail(),
        "proxy": netproxy.current(),
        "link": link_current(link_open),
        "link_options": link_options(),
    }