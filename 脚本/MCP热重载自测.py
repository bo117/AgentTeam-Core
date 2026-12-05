# -*- coding: utf-8 -*-
"""MCP 热重载自测：开关/安装一个 server 后，**其余 server 的子进程原地复用**。

>> 为什么要专门测这个 <<
2026-10-16 用户实测 T0：在面板上点一个 MCP 开关，**所有** server 在界面上
「自动停止」，下次使用还要全量重起 npx（十几秒一个）。
病根是 reset_manager 老实现直接 `_MANAGER = None` 整个重建 ——
注释写着「其余 server 继续复用」，实际引用全丢。
修法是 reload_changed()：只 drop 真变了的那一个。
这个测试锁住「不牵连」这个语义，防它悄悄退回去。

    .venv/Scripts/python.exe 脚本/MCP热重载自测.py

不依赖真实 npx：用假 host 替身（记录 drop/保留），测的是 manager 的
diff 语义，不是子进程本身 —— 子进程行为已由 MCP验收.py 真连验证。
"""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda import mcp as mcp_mod  # noqa: E402
from wda.mcp import MCPManager  # noqa: E402

fails = 0


def check(name: str, ok: bool, hint: str = "") -> None:
    global fails
    print(("  PASS  " if ok else "  FAIL  ") + name + ("" if ok or not hint else "\n         " + hint))
    if not ok:
        fails += 1


class FakeHost:
    """替身：记录 cfg 与是否被 drop，不真起子进程。"""

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.dropped = False

    @property
    def alive(self) -> bool:
        return not self.dropped

    def stop(self) -> None:
        self.dropped = True


def main() -> int:
    mgr = MCPManager()

    # --- 造假配置：A、B 都启用，C 关闭
    def make_cfg(name: str, enabled: bool = True, mark: str = "v1"):
        return mcp_mod.MCPServerConfig(
            name=name, command=f"cmd-{name}-{mark}", enabled=enabled)

    def set_cfg(mgr: MCPManager, cfgs) -> None:
        """把配置注入 manager —— monkeypatch 掉 load_config，
        不读真实配置文件（这里测的是 diff 语义，不是读盘）。"""
        cfgs = list(cfgs)
        mgr.load_config = lambda: (  # type: ignore[assignment]
            mgr.__dict__.update(_servers={c.name: c for c in cfgs})
            or list(mgr._servers.values()))

    cfg_a, cfg_b, cfg_c = make_cfg("甲"), make_cfg("乙"), make_cfg("丙", enabled=False)
    set_cfg(mgr, (cfg_a, cfg_b, cfg_c))
    mgr._loaded = True
    host_a, host_b = FakeHost(cfg_a), FakeHost(cfg_b)
    mgr._hosts = {"甲": host_a, "乙": host_b}
    mgr._tools = {"甲": ["t1"], "乙": ["t2"]}

    print("=" * 62)
    print("  MCP 热重载自测（不真起子进程，测 diff 语义）")
    print("=" * 62)

    # --- 场景 1：重读配置但什么都没变 → 谁都不动
    mgr.reload_changed()
    check("无变化时甲的 host 原地保留", mgr._hosts.get("甲") is host_a)
    check("无变化时乙的 host 原地保留", mgr._hosts.get("乙") is host_b)
    check("无变化时工具缓存不动", mgr._tools.get("甲") == ["t1"])

    # --- 场景 2：只关掉甲（enabled=False）→ 只 drop 甲，乙无恙
    set_cfg(mgr, (make_cfg("甲", enabled=False), cfg_b, cfg_c))
    mgr.reload_changed()
    check("关闭甲 → 甲被 drop", "甲" not in mgr._hosts and host_a.dropped)
    check("关闭甲 → 乙的 host 仍是原对象（没被重建）", mgr._hosts.get("乙") is host_b)
    check("关闭甲 → 乙的工具缓存还在", mgr._tools.get("乙") == ["t2"])

    # --- 场景 3：甲重新开启（配置变了）→ 甲重新可连（host 懒建），乙仍不动
    set_cfg(mgr, (make_cfg("甲"), cfg_b, cfg_c))
    mgr.reload_changed()
    check("重新开启甲 → 甲不在 hosts（等用时现连）", "甲" not in mgr._hosts)
    check("重新开启甲 → 乙仍原地保留", mgr._hosts.get("乙") is host_b)

    # --- 场景 4：甲的命令变了（配置 diff）→ 旧 host 被 drop
    mgr._hosts["甲"] = FakeHost(mgr._servers["甲"])
    old_a = mgr._hosts["甲"]
    mgr._tools["甲"] = ["t1"]
    set_cfg(mgr, (make_cfg("甲", mark="v2"), cfg_b, cfg_c))
    mgr.reload_changed()
    check("甲配置变了 → 旧 host 被 drop", old_a.dropped and "甲" not in mgr._hosts)

    # --- 场景 5：配置里删掉乙 → 乙被 drop
    set_cfg(mgr, (make_cfg("甲", mark="v2"), cfg_c))
    mgr.reload_changed()
    check("乙从配置删除 → host 被 drop", host_b.dropped and "乙" not in mgr._hosts)

    # --- 场景 6：reset_manager 全链路（真 manager + 注入配置）
    real = MCPManager()
    mcp_mod._MANAGER = real
    real_cfg = [make_cfg("甲"), make_cfg("乙", enabled=False)]
    set_cfg(real, real_cfg)
    real._loaded = True
    fh = FakeHost(make_cfg("甲"))
    real._hosts = {"甲": fh}
    # 让 reload_changed 读到「甲禁用」的新配置
    set_cfg(real, [make_cfg("甲", enabled=False), make_cfg("乙", enabled=False)])
    out = mcp_mod.reset_manager(disable="甲")
    check("reset_manager 返回同一实例（不整体重建）", out is real)
    check("reset_manager(disable) → 该 server 被 drop", fh.dropped and "甲" not in real._hosts)

    mcp_mod._MANAGER = None  # 收尾，别污染别的测试

    print()
    print(f"结果：{6 - fails if fails else 6} 项场景 / {'全部通过' if not fails else str(fails) + ' 项不通过'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
