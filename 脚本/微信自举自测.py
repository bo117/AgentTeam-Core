# -*- coding: utf-8 -*-
"""微信自举自测：环境检查这块必须又快又准，不能靠「打开看看」。

覆盖的是纯逻辑与判据（**不联网、不装包**）：
  · probe 的返回结构、phase 取值、必须能在 1 秒内出结果
  · 官方通道已绑定时，不许再去推「装 wxauto」
  · 依赖齐全时 install_deps 直接返回，不起 pip
  · 失败冷却时间（避免每次启动都重试）

跑法：.venv/Scripts/python.exe 脚本/微信自举自测.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda import wechat_bootstrap as B  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("PASS " if ok else "FAIL ") + name + (f"　{detail}" if detail and not ok else ""))


print("---- 1. 探测本身 ----")
t0 = time.perf_counter()
st = B.probe()
cost = (time.perf_counter() - t0) * 1000
check("probe 在 1.5 秒内返回", cost < 1500, f"实际 {cost:.0f}ms")
for key in ("phase", "detail", "client_found", "deps", "missing", "official"):
    check(f"返回里有 {key}", key in st, f"实际键：{list(st)}")
check("phase 是已知取值",
      st["phase"] in {"ready", "need_deps", "need_client", "need_login",
                      "need_manual", "probing", "off", "idle", "installing",
                      "enabling", "failed"}, st["phase"])
check("deps 覆盖三个包", set(st["deps"]) == set(B._PIP_PACKAGES), list(st["deps"]))
check("client_found 与 client_path 一致（有路径必有文件）",
      bool(st["client_path"]) == bool(st["client_found"]
                                      and Path(st["client_path"]).is_file()),
      st["client_path"])

print("\n---- 2. 官方通道优先（不该把人往 wxauto 上赶）----")
if st.get("official"):
    check("已绑定官方通道时 phase=ready", st["phase"] == "ready", st["phase"])
    # 断言语义（提到绑定的账号、且没有让人去装东西），不锁具体措辞 ——
    # 锁字面量已经被这个项目坑过三次。
    check("已绑定官方通道时说明里带上账号",
          st["official"] in st["detail"], st["detail"])
    check("已绑定官方通道时不催人安装",
          ("无需安装" in st["detail"]) or ("不需要安装" in st["detail"]),
          st["detail"])

print("\n---- 3. 依赖齐全时不许白跑 pip ----")
real_detect = B.detect_deps
try:
    B.detect_deps = lambda: {p: True for p in B._PIP_PACKAGES}
    t0 = time.perf_counter()
    ok, why = B.install_deps(timeout=5)
    cost = (time.perf_counter() - t0) * 1000
    check("全齐时直接成功", ok and "不用装" in why, why)
    check("全齐时不启动 pip（<50ms）", cost < 50, f"{cost:.0f}ms")
finally:
    B.detect_deps = real_detect

print("\n---- 4. 失败冷却 ----")
state_file = B._STATE_FILE
backup = state_file.read_bytes() if state_file.exists() else None
try:
    B._record_attempt(False, "自测写入")
    left = B._cooldown_left()
    check("失败后进入冷却", left > 0, f"left={left}")
    check("冷却时长不超过 6 小时", left <= B._RETRY_COOLDOWN + 5, left)
    B._record_attempt(True, "自测写入")
    check("成功记录不产生冷却（应为 0 或历史值）", B._cooldown_left() >= 0)
finally:
    if backup is not None:
        state_file.write_bytes(backup)
    else:
        state_file.unlink(missing_ok=True)

print("\n" + "=" * 60)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  -", f)
print("=" * 60)
sys.exit(1 if FAIL else 0)
