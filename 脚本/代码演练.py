"""代码引擎演练 —— 不用启动程序，直接看到它到底怎么干活

## 为什么需要这个

用户 2026-10-13 说「还是不够好」，而且是**实际试过**得出的结论。
但查日志发现：今天**一次真实代码任务都没跑过**
（`grep -c "代码任务"` = 0），程序也没在运行（日志停在 20:55）。

所以有两种可能：
  a. 他试的时候程序/链路有问题，看到的不是 coding 能力
  b. 确实跑了，但结果不行，只是日志没记下来

**这两种的改法完全不同**，而我分不出来。

这个脚本就是来解决「分不出来」的：拿一个假模型跑完整流程，
把每一步都打出来 —— 读了什么、改了什么、验证了什么、评审说了什么。
看完就知道引擎的**行为**对不对，而不是靠猜。

跑法： .venv/Scripts/python.exe 脚本/代码演练.py
"""

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.coding import CodingEngine  # noqa: E402
from wda.coding.tools import tool_schemas  # noqa: E402
from wda.coding.workspace import Workspace  # noqa: E402


def banner(t):
    print()
    print("=" * 70)
    print(f"  {t}")
    print("=" * 70)


# --------------------------------------------------------------- 假项目
PROJ = Path(tempfile.mkdtemp(prefix="wda_demo_")) / "demo"
(PROJ / "src").mkdir(parents=True)

BUGGY = '''def add(a, b):
    # 故意有 bug：减号
    return a - b


def unused_helper(x):
    return x * 2
'''
(PROJ / "src" / "calc.py").write_text(BUGGY, encoding="utf-8")

TEST = '''from src.calc import add


def test_add():
    assert add(1, 2) == 3, "add 算错了"
'''
(PROJ / "tests").mkdir()
(PROJ / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")

banner("第 1 步：它看到的是什么（系统提示词长什么样）")
from wda.coding import prompts  # noqa: E402

built = prompts.build_system(
    Workspace(PROJ).repo_map(), str(tool_schemas()))
print(f"系统提示词总长：{len(built)} 字符")
for seg, label in [
    (prompts.CODER, "CODER"),
    (prompts.ENV_DIAGNOSIS, "环境诊断"),
]:
    print(f"  {label:10} {len(seg):>5} 字符")
print()
print("--- 项目结构那一段（模型据此判断去哪读）---")
repo = Workspace(PROJ).repo_map()
print(repo[:500])


# --------------------------------------------------------------- 假模型
class FakeAI:
    """按剧本回放的假模型。"""

    def __init__(self, script):
        self.script = script
        self.i = 0

    async def chat(self, messages, tools=None, **kw):
        if self.i >= len(self.script):
            self.i += 1
            from wda.ai.client import ChatResult
            return ChatResult(text='{"summary":"剧本走完了"}')
        step = self.script[self.i]
        self.i += 1
        from wda.ai.client import ChatResult
        return ChatResult(
            text=step.get("text", ""),
            tool_calls=[{'id': t.get('id'), 'name': t.get('name'), 'args': t.get('args', {})} for t in step.get("tools", [])])


banner("第 2 步：完整跑一次（模型先读、再改、引擎强制验证）")
# 剧本：先读文件 → 再改 → 再验证 → 调 done
# 关键点：**不给它 done 也能看到引擎会不会硬放过**
script = [
    {"text": "先看一下 calc.py", "tools": [
        {"id": "t1", "name": "read_file", "args": {"path": "src/calc.py"}}]},
    {"text": "把减号改成加号", "tools": [
        {"id": "t2", "name": "edit_file",
         "args": {"path": "src/calc.py", "find": "return a - b", "replace": "return a + b"}}]},
    {"text": "跑测试验证", "tools": [
        {"id": "t3", "name": "run", "args": {"command": "python -m pytest tests -q"}}]},
    {"text": "改好了", "tools": [
        {"id": "t4", "name": "done", "args": {"summary": "把 add 的减号改成加号，测试通过"}}]},
]

ws = Workspace(PROJ)
ws.scan()
executed = []


def executor(cmd, cwd):
    executed.append((cmd, cwd))
    import subprocess
    r = subprocess.run(cmd, shell=True, cwd=cwd,
                       capture_output=True, text=True, timeout=90)
    return r.returncode, (r.stdout + r.stderr)


ai = FakeAI(script)
eng = CodingEngine(PROJ, ai=ai, executor=executor, effort="fast")


async def run_demo():
    # >> run() 是普通协程，不是异步生成器 <<
    # 第一版写 `gen.__anext__()` 直接 AttributeError。
    # 生成器是内部的 _run_flow，run() 把它包在 _drive() 里跑完了。
    try:
        return await eng.run("把 add 的 bug 修了")
    except Exception as exc:  # noqa: BLE001
        import traceback
        print(f"（引擎抛了 {type(exc).__name__}：{exc}）")
        traceback.print_exc(limit=3)
        return None


res = asyncio.run(run_demo())

banner("第 3 步：它实际做了什么")
print("真正跑过的命令：")
for c, w in executed:
    print(f"  $ {c}\n    (cwd={w})")
print()
after = (PROJ / "src" / "calc.py").read_text(encoding="utf-8")
print("改完后的文件里有 `return a + b` 吗：", "return a + b" in after)
print()
if res is not None:
    print("引擎给出的结论：")
    print(f"  ok        = {getattr(res, 'ok', None)}")
    print(f"  verify    = {getattr(res, 'verify_status', None)}")
    print(f"  总结      = {(getattr(res, 'text', '') or '')[:200]}")
    print()
    print("它给用户看的执行步骤（这就是你会看到的过程）：")
    for s in (getattr(res, "steps", []) or [])[:15]:
        print(f"    · {s}")

banner("第 4 步：没验证就宣布完成，会被拦下吗")
# 第二次：剧本里直接调 done，不改不验证
script2 = [{"text": "我搞定了", "tools": [
    {"id": "d1", "name": "done", "args": {"summary": "我改好了"}}]}]
ai2 = FakeAI(script2)
eng2 = CodingEngine(PROJ, ai=ai2, executor=executor, effort="fast")


async def run2():
    try:
        return await eng2.run("随便说改好了")
    except Exception as exc:  # noqa: BLE001
        return exc


r2 = asyncio.run(run2())
print("引擎给的结论：")
if r2 is not None and not isinstance(r2, Exception):
    print(f"  ok     = {getattr(r2, 'ok', None)}")
    print(f"  verify = {getattr(r2, 'verify_status', None)}")
    print(f"  文案   = {(getattr(r2, 'text', '') or '')[:180]}")
else:
    print("  ", type(r2).__name__ if r2 else "（没返回结果）", getattr(r2, "", "") or "")
print()
print("→ 看上面第 2 步里 `ok` 的值：如果是 False 且提示要验证，")
print("  说明「不验证就说完成」这个老毛病已经被引擎挡住了。")

shutil.rmtree(PROJ.parent, ignore_errors=True)

print()
print("=" * 70)
print("看完上面四步，你就知道差在哪了：")
print("  · 第 1 步：它'看到'的东西够不够（提示词 + 项目结构）")
print("  · 第 2 步：它'看到'的东西里有没有它需要的关键信息")
print("  · 第 3 步：它实际的动作对不对（改了没、验证没）")
print("  · 第 4 步：它的自我约束有没有生效")
print("=" * 70)