"""开机自动启动。

用户原话（2026-10-14）：设置面板「设置能给的东西太少了」。
自启是他点名的四项之一。

为什么用注册表 `Run` 项而不是「启动文件夹快捷方式」：

- **启动文件夹**里塞 `.lnk`，路径一旦变（用户挪了文件、重装）就**静默失效**，
  而用户看不出「为什么开机不启动了」。
- 注册表 `Run` 指向一个**绝对路径 + 参数**，
  路径变了 `is_enabled()` 会如实返回「当前路径不对」，
  面板上直接显示出来 —— **失效是可见的**。

>>> 写 `Run` 项是改系统设置，属于有副作用的动作<<
所以它走 `wda/security.py` 的风险标签登记（`ACTION_RISK_TAGS`），
不进 AI 可调用的工具表：用户从设置里点，不该经过模型。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .config import ROOT
from .logging_setup import get_logger

log = get_logger("autostart")

#: 启动项名字。改了就等于换了入口 —— 用户会以为没生效。
_RUN_NAME = "Agent Team"

_IS_WIN = os.name == "nt"


def _run_key() -> str:
    return r"Software\Microsoft\Windows\CurrentVersion\Run"


def _command() -> str:
    """要注册的命令行。

    **必须带引号**：项目路径里可能有空格（比如放在 `D:/我的项目/` 下），
    不加引号的路径会被 Windows 从第一个空格处截断 —— 表现为「偶尔启动不了」。
    这个坑很隐蔽，因为开发机上往往没有空格。
    """
    if _IS_WIN:
        py = sys.executable
        launcher = ROOT / "启动.py"
        if Path(py).name.lower().startswith("python"):
            return f'"{py}" "{launcher}"'
        # 打包成 exe 之后 sys.executable 就是那个 exe 本身
        return f'"{py}"'
    # 非 Windows：桌面环境自启先不实现，明确说做不到比假装能做好
    return ""


def is_supported() -> bool:
    return _IS_WIN


def is_enabled() -> bool:
    """当前是不是「已开且指向正确」。

    >> 分三态，不是一个布尔<<
    用户看到「已开启」但实际指向一个已经不存在的路径时，
    会以为开机自启在工作 —— 而它**根本没在启动**。
    所以要能说清「关了 / 开着且路径对/ 开着但路径失效了」。
    """
    if not _IS_WIN:
        return False
    try:
        import winreg
    except ImportError:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _run_key()) as k:
            val, _ = winreg.QueryValueEx(k, _RUN_NAME)
    except OSError:
        return False
    val = str(val or "").strip()
    if not val:
        return False
    # 路径变了也报 False，并在 detail 里说清 —— 失效必须可见
    return _path_exists(val)


def detail() -> dict:
    """给设置面板用：状态 + 说清原因。"""
    if not _IS_WIN:
        return {"supported": False, "enabled": False,
                "reason": "这个功能目前只支持 Windows。"}
    if not is_enabled():
        return {"supported": True, "enabled": False, "reason": ""}
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _run_key()) as k:
            val, _ = winreg.QueryValueEx(k, _RUN_NAME)
        if not _path_exists(str(val or "")):
            return {"supported": True, "enabled": False,
                    "reason": f"已开，但指向的路径不存在了（{val}）。"
                              f"关掉再开一次就能修正。"}
    except Exception:  # noqa: BLE001
        pass
    return {"supported": True, "enabled": True, "reason": ""}


def _path_exists(cmd: str) -> bool:
    """从命令行里抠出可执行文件路径，判断它还在不在。

    >> 未加引号的路径 + 目录名带空格，这里原来会误判<<
    原来是 `s.split(" ")[0]` —— 对
    `C:/Program Files/x/app.exe` 会切出 `C:/Program`，
    那个目录不存在 → **报「路径失效了」**。
    而用户明明是自己写的自启项、路径是对的。

    后果：面板上显示「已开，但指向的路径不存在了」，
    用户会以为坏了，去删了重建 —— 而重建还是会走同一条路，
    于是**怎么弄都修不好**。

    修法：加引号的一律取引号内；没加引号的**整串都当路径**
    （去掉可能的参数）。
    """
    s = (cmd or "").strip()
    if not s:
        return False
    if s.startswith('"'):
        end = s.find('"', 1)
        p = s[1:end] if end > 0 else s.strip('"')
    else:
        # >> 不要按空格切 <<
        # Windows 上 `C:\Program Files\...` 这种没加引号的写法很常见
        # （注册表里手工填的、其他工具写进去的）。
        # 整串当路径；只有当它确实不是个存在的文件时，
        # 才退一步把最后一个空格后的内容当参数去掉。
        p = s
        if not Path(p).exists() and " " in s:
            p = s.rsplit(" ", 1)[0]
    p = p.strip('"').strip()
    if not p:
        return False
    try:
        return Path(p).exists()
    except OSError:
        return False


def set_enabled(on: bool) -> dict:
    """开 / 关自启。返回 {ok, detail}。

    **失败必须带原因**，不能静默返回 False ——
    注册表写入失败（权限不足、组策略锁定）时用户只会看到
    「点了没反应」。
    """
    if not _IS_WIN:
        return {"ok": False, "detail": "这个功能目前只支持 Windows。"}
    try:
        import winreg
    except ImportError:
        return {"ok": False, "detail": "这个环境没有 winreg，做不了。"}

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _run_key(),
                            0, winreg.KEY_SET_VALUE) as k:
            if on:
                cmd = _command()
                if not cmd:
                    return {"ok": False, "detail": "找不到可执行文件路径。"}
                winreg.SetValueEx(k, _RUN_NAME, 0, winreg.REG_SZ, cmd)
                log.info("已开启开机自启：%s", cmd)
                return {"ok": True, "detail": "已开启，下次开机自动运行。"}
            try:
                winreg.DeleteValue(k, _RUN_NAME)
            except FileNotFoundError:
                # 本来就没有 = 已经是关的，当成功。
                # 报失败会让用户以为出错了，其实状态是对的。
                return {"ok": True, "detail": "已经是关闭状态。"}
            log.info("已关闭开机自启")
            return {"ok": True, "detail": "已关闭。"}
    except PermissionError as exc:
        return {"ok": False, "detail": f"注册表写入被拒绝：{exc}"}
    except OSError as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"写入失败：{exc}"}
    except Exception as exc:  # noqa: BLE001
        log.error("设置开机自启出错", exc_info=True)
        return {"ok": False, "detail": f"出错了：{exc}"}