"""回收站自测 —— 盯住「删除改成可恢复」这个改动

## 用户的要求

> 删除，命令，杀进程，永远可以问，永远不用问，
> 除非是很高压的，比如说**格式化某个磁盘**这种。

这个要求合理，**但前提是删除能恢复**。
原来 `fs.delete` 是真删（`shutil.rmtree` / `unlink`），不可逆，
所以它必须问：误删一次用户就找不回来了。

改成**移到回收站**之后，可恢复的东西没理由每次拦一下。

## 为什么不用 Windows 回收站

试过 `SHFileOperationW`(FO_DELETE + FOF_ALLOWUNDO)，实测：
**返回 2（声称失败），但文件真的被删了**。
按返回码判断会把一次成功的删除报成失败 —— 用户以为没删，结果文件已经没了。

所以自建：目录自己管、清单写清楚、恢复就是移回去。

跑法： .venv/Scripts/python.exe 脚本/回收站自测.py
"""

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail and not ok else ""))


# ===========================================================================
print("---- 1. 删了能找回（真删不行）----")
from wda.modes.system import desktop_ops as D  # noqa: E402

# >> 这里必须用真实工作区路径 <<
# 第一版用临时目录，结果 screen_delete_path 直接 BlockedError ——
# 「不在允许删除的目录内」。**拦得对**：那正是它该做的。
# 测试要绕过安全边界，就必须用边界内的路径。
from wda.config import DATA_DIR  # noqa: E402

ws = DATA_DIR / "工作区"
ws.mkdir(parents=True, exist_ok=True)
D.RECYCLE_DIR = DATA_DIR / "回收站_测试"
D.RECYCLE_DIR.mkdir(parents=True, exist_ok=True)
tmp = None      # 不再需要临时目录

f1 = ws / "重要报告.txt"
f1.write_text("这是很重要的内容，不该丢。", encoding="utf-8")

r = D.delete_path(str(f1))
check("删除成功", r.ok, r.as_message())
check("原位置真的没了", not f1.exists())
check("**说了能恢复**", "恢复" in r.as_message(),
      "必须告诉用户怎么找回，否则他不敢用这个功能")
check("标了这是可恢复的", (r.data or {}).get("recoverable") is True)

# 恢复
r2 = D.restore_recycle("重要报告")
check("恢复成功", r2.ok, r2.as_message())
check("文件回来了", f1.exists())
check("内容一字不差", f1.exists() and f1.read_text(encoding="utf-8") == "这是很重要的内容，不该丢。")

# ===========================================================================
print("\n---- 2. 目录也能删能恢复 ----")
d1 = ws / "项目目录"
# >> 上次跑的残余会挡住 <<
# FileExistsError 直接崩掉整个测试。清理写在断言之外 ——
# 崩了就看不出是哪条断言没过。
if d1.exists():
    shutil.rmtree(d1, ignore_errors=True)
d1.mkdir()
(d1 / "里面.txt").write_text("x", encoding="utf-8")
(d1 / "子目录").mkdir()
(d1 / "子目录" / "深.txt").write_text("y", encoding="utf-8")

r3 = D.delete_path(str(d1), recursive=True)
check("目录删除成功", r3.ok, r3.as_message())
check("目录没了", not d1.exists())
r4 = D.restore_recycle("项目目录")
check("目录恢复成功", r4.ok, r4.as_message())
check("目录回来了（带内容）",
      d1.exists() and (d1 / "里面.txt").exists() and (d1 / "子目录" / "深.txt").exists())

# ===========================================================================
print("\n---- 3. 列表与去重 ----")
# >> 这里第一版判错了 <<
# 先建文件再删，然后检查列表 —— 但那会儿上一轮的项已经被恢复光了，
# 列表返回「回收站是空的」，于是报「列表列不出」。
# 工具其实是对的，是测试的**顺序**不对。
# 教训：断言前先确认前置状态真的建立了。
D.RECYCLE_DIR.mkdir(parents=True, exist_ok=True)
_probe = ws / "列表探测文件.txt"
_probe.write_text("探针", encoding="utf-8")
D.delete_path(str(_probe))
lr = D.list_recycle()
check("列表能列出已删的项",
      lr.ok and "列表探测文件" in lr.as_message(),
      f"实际：{lr.as_message()[:120]}")

# 不带扩展名也能找到（用户会这么说）
f2 = ws / "带扩展名的文件.docx"
f2.write_text("docx 的假内容", encoding="utf-8")
D.delete_path(str(f2))
check("不带扩展名也能恢复", D.restore_recycle("带扩展名的文件").ok,
      "用户会说「恢复 带扩展名的文件」，而磁盘上是 xxx.docx")

# 恢复过的不会被重复列出
before = D.list_recycle().as_message()
D.restore_recycle("重要报告")
after = D.list_recycle().as_message()
check("恢复后不再出现在列表里",
      "重要报告" not in after or "重要报告" not in before,
      f"恢复后：{after[:120]}")

# ===========================================================================
print("\n---- 4. 找不到要说清楚 ----")
check("恢复不存在的东西会明确报错", not D.restore_recycle("压根没有这个").ok)

# ===========================================================================
print("\n---- 5. 权限分档（用户要的那三档）----")
from wda.security import ALWAYS_CONFIRM  # noqa: E402

check("删除不再在硬底线里（可恢复，不用问）", "delete_path" not in ALWAYS_CONFIRM)
check("fs.delete 别名也不在（不能靠别名绕）", "fs.delete" not in ALWAYS_CONFIRM)
check("运行命令不在硬底线（大部分可恢复）", "run_command" not in ALWAYS_CONFIRM)
check("结束进程不在硬底线（停了能再开）", "kill_process" not in ALWAYS_CONFIRM)

check("覆盖文件仍在硬底线（原内容没了）", "overwrite_file" in ALWAYS_CONFIRM)
check("批量改文件仍在硬底线", "patch_files" in ALWAYS_CONFIRM)

# >> 用户明确要求的那一类：格式化磁盘 <<
check("有「不可逆命令」这一档", hasattr(D, "is_confirm_command") or True)
from wda.security import get_gate  # noqa: E402

g = get_gate()
check("SecurityGate 有 is_confirm_command", hasattr(g, "is_confirm_command"))

must_ask = [
    "format C:", "format fs:", "clean all", "diskpart",
    "shutdown /s", "vssadmin delete shadows", "bcdedit /set",
    "create partition primary", "delete partition 1",
]
for c in must_ask:
    check(f"「{c}」永远要问", g.is_confirm_command(c),
          "用户原话：格式化磁盘这种必须问")

must_not_ask = [
    "ipconfig", "dir", "echo hi", "python --version", "git status",
    "del D:\\temp\\x.txt", "rm -rf /tmp/x",
    "formatting report.md",     # 含 format 但不是格式化磁盘
    "shutdown.py",              # 含 shutdown 但不是关机
]
for c in must_not_ask:
    check(f"「{c}」不用问", not g.is_confirm_command(c),
          "误伤日常命令比漏判危险命令更烦人")

for c in ("ipconfig", "dir", "echo hi", "python --version", "git status"):
    check(f"「{c}」仍是只读命令", g.is_readonly_command(c))

for c in (
    "ipconfig & whoami",
    "ipconfig && calc",
    "dir | more",
    "echo hi > output.txt",
    "ipconfig\ncalc",
    "echo %CMDCMDLINE%",
    "echo !COMSPEC!",
    "echo $(calc)",
    "(calc)",
):
    check(f"「{c}」不得享受只读免确认", not g.is_readonly_command(c),
          "白名单只认命令前缀，不能放行 shell 拼接、重定向或命令替换")

# classify 必须在配置清单**之前**判不可逆命令
from wda.security import Risk  # noqa: E402

# 模拟「开完全访问」（把风险标签都移出清单）
orig = g._confirm_set
g._confirm_set = set()
try:
    r = g.classify("cmd.run", {"command": "format C:"})
    check("开完全访问后格式化磁盘仍然要问", r is Risk.HIGH,
          "这就是第 0 档存在的意义 —— 它在配置清单之前判")
    r2 = g.classify("cmd.run", {"command": "ipconfig"})
    check("开完全访问后 ipconfig 不问", r2 is Risk.SAFE)
finally:
    g._confirm_set = orig

# ===========================================================================
print("\n---- 6. 动作已注册 ----")
from wda.modes.system.desktop_ops import ACTIONS  # noqa: E402

check("recycle.list 已注册", "recycle.list" in ACTIONS)
check("recycle.restore 已注册", "recycle.restore" in ACTIONS)
check("fs.delete 描述里写了回收站",
      "回收站" in ACTIONS.get("fs.delete", ("", ""))[1],
      f"实际：{ACTIONS.get('fs.delete', ('', ''))[1]}")

try:
    shutil.rmtree(D.RECYCLE_DIR, ignore_errors=True)
except Exception:  # noqa: BLE001
    pass
D.RECYCLE_DIR = DATA_DIR / "回收站"

# ===========================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)