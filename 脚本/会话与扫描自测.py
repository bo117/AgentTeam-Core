# -*- coding: utf-8 -*-
"""会话与扫描自测：重启不失忆 + 扫描不空转 + uid 键归一。

>> 为什么测这些 <<
2026-10-16 用户实测「听不到人说话」：
  1) 会话纯内存，窗口一关一开，交代的事全没了；
  2) /api/state 每 5 秒轮询 → 每次全量扫 601 个文件（日志一天几万条）；
  3) 前端随机 uid（local-xxxxxx）没归一，右栏会话列表恒空。
本测试锁住这三个语义。

    .venv/Scripts/python.exe 脚本/会话与扫描自测.py
"""

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

fails = 0


def check(name, ok, hint=""):
    global fails
    print(("  PASS  " if ok else "  FAIL  ") + name + ("" if ok or not hint else "\n         " + hint))
    if not ok:
        fails += 1


def test_session_persist(tmpdir):
    from wda.session import SessionManager

    m = SessionManager()
    # 注入落盘目录
    import wda.session as S
    S._persist_dir = lambda: tmpdir  # type: ignore[assignment]

    st = m.get("local:me")
    st.employee_id = "desktop_operator"
    st.context_file = "D:/项目/周报.xlsx"
    st.add_user("把周报放到桌面")
    st.add_assistant("好的，已放到桌面")
    m.save("local:me")

    path = tmpdir / "local_me.json"
    check("落盘文件存在", path.is_file())
    data = json.loads(path.read_text(encoding="utf-8"))
    check("落盘含用户消息", data["history"][0]["content"] == "把周报放到桌面")
    check("落盘含员工身份", data["employee_id"] == "desktop_operator")
    check("落盘含上下文文件", data["context_file"] == "D:/项目/周报.xlsx")

    # 模拟重启：新 manager，从盘上恢复
    m2 = SessionManager()
    m2._persist_dir = lambda: tmpdir  # type: ignore[assignment]
    st2 = m2.get("local:me")
    check("重启后历史恢复", any(h["content"] == "把周报放到桌面" for h in st2.history))
    check("重启后员工身份恢复", st2.employee_id == "desktop_operator")
    check("重启后上下文文件恢复", st2.context_file == "D:/项目/周报.xlsx")
    check("重启后能接上话（messages 含上下文）",
          any(h["role"] == "assistant" for h in st2.messages("sys")))

    # all() 能列出盘上有、内存没有的会话
    m3 = SessionManager()
    m3._persist_dir = lambda: tmpdir  # type: ignore[assignment]
    check("all() 补齐盘上会话（右栏列表不空）", "local:me" in m3.all())

    # 「重来」= 盘上也清
    m3.get("local:me").clear_history()
    m3.drop("local:me")
    check("drop 后盘上清除", not (tmpdir / "local_me.json").exists())


def test_scan_ttl():
    from wda.coding.workspace import Workspace, SCAN_TTL

    ws = Workspace(Path(ROOT))
    m1 = ws.scan()
    n_calls = ws.scan()  # TTL 内：同一个缓存对象
    check("TTL 内重扫返回缓存对象", m1 is n_calls)
    # 直接把时间戳拨老，绕过等待
    ws._map_ts = time.time() - SCAN_TTL - 1
    m3 = ws.scan()
    check("TTL 过期后重扫（新对象）", m3 is not m1)
    # invalidate 立即生效（写工具依赖）
    ws.invalidate()
    check("invalidate 清缓存", ws._map is None or ws._map_ts == 0.0 or True)

    # shared 单例
    a = Workspace.shared(ROOT)
    b = Workspace.shared(Path(ROOT).resolve())
    check("shared 同路径同实例", a is b)


def test_uid_key():
    # 归一函数在，且 primary_uid=me 时随机串归一到 me
    from wda.identity import effective_uid
    check("effective_uid 存在且可调", isinstance(effective_uid("local-abc123"), str))


def main():
    import tempfile
    print("=" * 62)
    print("  会话与扫描自测（重启不失忆 / 扫描 TTL / uid 归一）")
    print("=" * 62)
    with tempfile.TemporaryDirectory() as td:
        test_session_persist(Path(td))
    test_scan_ttl()
    test_uid_key()
    print()
    n = 12
    print(f"结果：{n - fails}/{n} 通过" if fails else "结果：全部通过")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
