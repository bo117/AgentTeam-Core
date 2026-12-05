#!/usr/bin/env python
"""编码能力基准 —— 用一个可复现的数字回答「它到底多强」。

为什么要有这个东西
----------------
用户的原话：「在同等模型的情况下，他的编程能力到底有多强！」

**这个问题不能靠感觉回答，也不能靠看别人家的宣传。** 只有一个办法：
拿同一批任务、同一个模型，跑一遍，看通过率。

  模型决定上限，**外面的脚手架（提示词、工具、验证循环）决定你能拿到多少**。
  同一个模型，换个脚手架，通过率能差一倍以上 —— 这就是要看数字的原因。

怎么用
------
    # 带真实模型跑（需要 API Key）
    .venv\\Scripts\\python 脚本\\编码基准.py

    # 只看脚手架是否正常（用脚本化的"完美解"，不需要 Key）
    .venv\\Scripts\\python 脚本\\编码基准.py --selftest

    # 换档位、换任务
    .venv\\Scripts\\python 脚本\\编码基准.py --effort fast
    .venv\\Scripts\\python 脚本\\编码基准.py --only 二分查找

评分口径（写清楚，免得自欺）
------------------------
  · **判分只看独立复核**：Agent 说自己做完不算，跑我们自己的验收测试才算
  · 每题的验收测试在 Agent 结束后由基准脚本**单独跑一遍**
  · 记三件事：通过率、平均轮数、平均耗时 —— 只报通过率会掩盖"靠堆轮数硬磨"
  · **不修改题目去迁就实现**。任务定了就不动

关于和别家对比
------------
这个脚本只能测自己。要和 Codex / Claude Code 对比，得**在同一个模型下、
用同一批任务**分别跑 —— 那需要你手上有那些工具。
我能做的是：把标尺做标准（任务公开、判分独立、可复现），
这样谁跑出来的数都可比。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


# ================================================================== 任务定义


@dataclass
class Task:
    name: str
    #: 给 Agent 的自然语言需求
    prompt: str
    #: 起始文件：相对路径 -> 内容
    files: dict[str, str]
    #: 验收测试（由基准单独跑，不看 Agent 说什么）
    verify: str
    #: 考什么能力
    skill: str = ""


def _t(name, prompt, files, verify, skill=""):
    return Task(name, prompt, files, verify, skill)


TASKS: list[Task] = [
    _t(
        "修二分查找的边界",
        "binary_search.py 里的二分查找有一个边界 bug，某些情况下会漏掉目标。"
        "请修好它，并确保 test_binary_search.py 全部通过。",
        {
            "binary_search.py": '''"""二分查找。"""


def bsearch(arr, target):
    lo, hi = 0, len(arr) - 1
    while lo < hi:                     # BUG：应该是 lo <= hi
        mid = (lo + hi) // 2
        if arr[mid] == target:
            return mid
        if arr[mid] < target:
            lo = mid + 1
        else:
            hi = mid - 1
    return -1
''',
            "test_binary_search.py": '''from binary_search import bsearch


def test_found():
    assert bsearch([1, 2, 3, 4, 5], 3) == 2


def test_first_element():
    assert bsearch([1, 2, 3], 1) == 0


def test_last_element():
    assert bsearch([1, 2, 3], 3) == 2


def test_missing():
    assert bsearch([1, 2, 3], 9) == -1


def test_empty():
    assert bsearch([], 1) == -1


def test_single():
    assert bsearch([7], 7) == 0
''',
            "pytest.ini": "[pytest]\n",
        },
        "定位边界条件 + 最小改动",
    ),
    _t(
        "加参数并同步所有调用方",
        "report.py 里的 render 函数需要增加一个 prefix 参数（默认空字符串），"
        "加在每行开头。注意要同步修改所有调用方，别改坏现有的。",
        {
            "report.py": '''"""报表渲染。"""


def render(rows):
    return "\\n".join(str(r) for r in rows)


def render_all(tables):
    return [render(t) for t in tables]
''',
            "app.py": '''from report import render, render_all


def main():
    print(render([1, 2, 3]))
    print(render_all([[1], [2]]))
    return 0
''',
            "test_report.py": '''from report import render, render_all


def test_render_basic():
    assert render([1, 2, 3]) == "1\\n2\\n3"


def test_render_prefix():
    assert render([1, 2], prefix="> ") == "> 1\\n> 2"


def test_render_prefix_default_empty():
    assert render(["a"]) == "a"


def test_render_all_still_works():
    assert render_all([[1, 2]]) == ["1\\n2"]


def test_app_imports():
    import app
    assert app.main() == 0
''',
            "pytest.ini": "[pytest]\n",
        },
        "接口变更 + 全量同步调用方（最容易漏的活）",
    ),
    _t(
        "处理 None 和空输入",
        "统计模块 stats.py 遇到空列表或 None 会崩。请让它健壮起来："
        "空输入返回 None，遇到 None 元素要跳过，不要抛异常。",
        {
            "stats.py": '''"""简单统计。"""


def mean(nums):
    return sum(nums) / len(nums)


def maximum(nums):
    return max(nums)


def summary(nums):
    return {"mean": mean(nums), "max": maximum(nums), "count": len(nums)}
''',
            "test_stats.py": '''from stats import mean, maximum, summary


def test_mean_normal():
    assert mean([1, 2, 3]) == 2


def test_mean_empty():
    assert mean([]) is None


def test_mean_none():
    assert mean(None) is None


def test_mean_with_none_items():
    assert mean([1, None, 3]) == 2


def test_maximum_empty():
    assert maximum([]) is None


def test_maximum_with_none_items():
    assert maximum([None, 5, 2]) == 5


def test_summary_empty():
    s = summary([])
    assert s["count"] == 0 and s["mean"] is None


def test_summary_normal():
    s = summary([1, 2, 3])
    assert s["mean"] == 2 and s["max"] == 3 and s["count"] == 3
''',
            "pytest.ini": "[pytest]\n",
        },
        "边界防御（空/None），不改正常路径行为",
    ),
    _t(
        "消除重复代码",
        "有三个函数各写了一遍同样的「去掉空行」逻辑。请提取成一个公共函数复用，"
        "保持对外行为完全一致。",
        {
            "clean.py": '''"""文本清洗。"""


def clean_a(lines):
    out = []
    for ln in lines:
        if ln and ln.strip():
            out.append(ln)
    return out


def clean_b(lines):
    out = []
    for ln in lines:
        if ln and ln.strip():
            out.append(ln)
    return out


def count_lines(lines):
    n = 0
    for ln in lines:
        if ln and ln.strip():
            n += 1
    return n
''',
            "test_clean.py": '''from clean import clean_a, clean_b, count_lines


def test_same_behavior():
    data = ["a", "", "  ", "b"]
    assert clean_a(data) == ["a", "b"]
    assert clean_b(data) == ["a", "b"]
    assert count_lines(data) == 2


def test_all_empty():
    assert clean_a([]) == []
    assert clean_b(["", " "]) == []
    assert count_lines([]) == 0


def test_no_shared_helper_duplication():
    """真正考的是：重复逻辑有没有被抽出来。
    直接数「同样的循环体出现了几次」——超过一次就是没重构。"""
    import inspect
    import clean
    src = inspect.getsource(clean)
    # 三个函数体里不应该各自再写一遍同样的判断
    assert src.count("if ln and ln.strip()") <= 1, "重复逻辑没有抽出来"
''',
            "pytest.ini": "[pytest]\n",
        },
        "重构（提取公共逻辑），且不改变对外行为",
    ),
    _t(
        "跨文件改接口",
        "config.py 的 get 函数返回值从「直接返回」改成「带默认值的字典查表」。"
        "同时 service.py 和 cli.py 都在用旧的返回格式，请一并改好，"
        "让三个文件的测试都通过。",
        {
            "config.py": '''"""配置读取。"""

DEFAULTS = {"host": "127.0.0.1", "port": 8080}


def get(key):
    """返回 (值, 是否来自默认值)。"""
    if key in DEFAULTS:
        return DEFAULTS[key], True
    return None, False
''',
            "service.py": '''from config import get


def endpoint():
    host = get("host")
    port = get("port")
    return f"{host}:{port}"


def missing():
    return get("nope")
''',
            "cli.py": '''from config import get


def show(key):
    return f"{key} = {get(key)}"
''',
            "test_all.py": '''from config import get
from service import endpoint, missing
import os

os.environ.setdefault("WDA_SELFTEST", "1")  # 自测不拉 MCP 子进程
from cli import show


def test_get():
    assert get("host") == ("127.0.0.1", True)
    assert get("nope") == (None, False)


def test_endpoint_uses_value_not_tuple():
    """endpoint 必须取元组的第一个元素，不能把整个元组拼进字符串。"""
    assert endpoint() == "127.0.0.1:8080"


def test_missing():
    assert missing() == (None, False)


def test_cli_uses_value():
    assert show("port") == "port = 8080"
''',
            "pytest.ini": "[pytest]\n",
        },
        "改了底层返回格式后，找出所有受影响的地方",
    ),
]


# ================================================================== 跑一个任务


@dataclass
class Outcome:
    name: str
    skill: str
    ok: bool
    turns: int = 0
    seconds: float = 0.0
    verified: bool = False
    summary: str = ""
    detail: str = ""
    touched: list[str] = field(default_factory=list)


def make_repo(task: Task) -> Path:
    d = Path(tempfile.mkdtemp(prefix="bench-"))
    for rel, content in task.files.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return d


def independent_check(repo: Path) -> tuple[bool, str]:
    """**独立复核** —— 不信 Agent 说自己做完了，我们单独跑一遍它的验收测试。

    这一步是整套基准可信的前提。如果拿 Agent 的自述当分数，
    那测的是「它会不会吹」，不是「它做没做对」。
    """
    try:
        p = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--no-header", "-x"],
            cwd=str(repo), capture_output=True, timeout=180,
        )
        out = ((p.stdout or b"") + (p.stderr or b"")).decode("utf-8", "replace")
        return p.returncode == 0, out.strip()
    except subprocess.TimeoutExpired:
        return False, "验收测试超时"
    except Exception as exc:  # noqa: BLE001
        return False, f"验收测试跑不起来：{exc}"


async def run_task(task: Task, ai, effort: str) -> Outcome:
    from wda.coding import CodingEngine

    repo = make_repo(task)
    t0 = time.perf_counter()
    try:
        eng = CodingEngine(
            repo, ai=ai,
            executor=lambda c, w: _exec(c, w),
            effort=effort,
        )
        res = await eng.run(task.prompt)
        secs = time.perf_counter() - t0

        ok, detail = independent_check(repo)
        return Outcome(
            name=task.name, skill=task.skill,
            ok=ok,                      # ← 只看独立复核，不看 res.ok
            turns=res.turns, seconds=secs,
            verified=res.verified, summary=res.summary[:200],
            detail=detail.splitlines()[-1][:120] if detail else "",
            touched=res.touched,
        )
    except Exception as exc:  # noqa: BLE001
        return Outcome(task.name, task.skill, False,
                       seconds=time.perf_counter() - t0,
                       detail=f"引擎异常：{type(exc).__name__}: {exc}"[:150])
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def _exec(command: str, cwd: str):
    """同步执行器。基准里要的是真实输出，不需要走安全闸门。"""
    try:
        p = subprocess.run(command, shell=True, cwd=cwd,
                           capture_output=True, timeout=180)
        out = ((p.stdout or b"") + (p.stderr or b"")).decode("utf-8", "replace")
        return p.returncode, out.strip()
    except subprocess.TimeoutExpired:
        return 124, "命令超时"
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)


# ================================================================== 自检模式


# ================================================================== 主


def _need_key() -> tuple[bool, str]:
    try:
        from wda.ai import get_ai

        ep = get_ai().endpoint
        if ep.api_key:
            return True, f"{ep.provider_label} · {ep.model}"
        return False, "未配置 API Key"
    except Exception as exc:  # noqa: BLE001
        return False, f"读配置失败：{exc}"


def _selftest() -> int:
    """确认基准脚本本身能正确判分。

    做法：造一个**故意做错**的实现，确认判定为失败；
    再造一个做对的，确认判定为通过。
    判分逻辑坏了，整个基准的数字都不可信。
    """
    print("基准自检（不调模型，只验判分逻辑）")
    print("-" * 66)
    ok_all = True

    for task in TASKS[:1]:
        # 失败态：原样不动
        repo = make_repo(task)
        good, out = independent_check(repo)
        print(f"  {'PASS' if not good else 'FAIL':<5} 原始（有 bug）应判失败"
              + ("" if not good else "   ← 判分太松，会把没修的判成修好"))
        ok_all &= not good
        shutil.rmtree(repo, ignore_errors=True)

        # 成功态：手工改对
        repo = make_repo(task)
        bs = repo / "binary_search.py"
        bs.write_text(
            bs.read_text(encoding="utf-8").replace("while lo < hi:", "while lo <= hi:"),
            encoding="utf-8")
        good2, out2 = independent_check(repo)
        print(f"  {'PASS' if good2 else 'FAIL':<5} 修好之后应判通过"
              + ("" if good2 else f"   ← {out2.splitlines()[-1][:60] if out2 else ''}"))
        ok_all &= good2
        shutil.rmtree(repo, ignore_errors=True)

    # 其余任务：确认验收测试在「未修改」状态下是失败的（否则题目本身是假的）
    print("\n  确认每个任务的验收测试在初始状态下确实失败：")
    for task in TASKS[1:]:
        repo = make_repo(task)
        good, out = independent_check(repo)
        mark = "PASS" if not good else "FAIL"
        extra = "" if not good else "   ← 初始就通过，这题没有区分度"
        print(f"  {mark:<5} {task.name}{extra}")
        ok_all &= not good
        shutil.rmtree(repo, ignore_errors=True)

    print("\n" + "-" * 66)
    print("判分逻辑自检通过。" if ok_all else "判分逻辑有问题，先修基准再谈分数。")
    return 0 if ok_all else 1


async def _run(args) -> int:
    have_key, who = _need_key()
    if not have_key:
        print(f"跑不了真实基准：{who}\n")
        print("基准需要真实模型。要么先配 Key（控制台「设置」里填），")
        print("要么先跑 `--selftest` 确认真实基准的判分逻辑是好的。")
        return 2

    from wda.ai import get_ai

    tasks = TASKS
    if args.only:
        tasks = [t for t in TASKS if args.only in t.name]
        if not tasks:
            print(f"没有名字含「{args.only}」的任务。现有：")
            for t in TASKS:
                print(f"  {t.name}")
            return 2

    print(f"编码能力基准   {who}   强度={args.effort}   任务 {len(tasks)} 个")
    print("-" * 66)

    outcomes: list[Outcome] = []
    for i, task in enumerate(tasks, 1):
        print(f"\n[{i}/{len(tasks)}] {task.name}")
        print(f"       考的是：{task.skill}")
        o = await run_task(task, get_ai(), args.effort)
        outcomes.append(o)
        print(f"       {'通过' if o.ok else '没通过'}   "
              f"{o.turns} 轮 · {o.seconds:.0f}s"
              + (f" · {o.detail}" if not o.ok and o.detail else ""))

    passed = sum(1 for o in outcomes if o.ok)
    total = len(outcomes)
    avg_t = sum(o.turns for o in outcomes) / max(1, total)
    avg_s = sum(o.seconds for o in outcomes) / max(1, total)

    print("\n" + "=" * 66)
    print(f"通过率   {passed}/{total}    {passed / max(1, total) * 100:.0f}%")
    print(f"平均轮数 {avg_t:.1f}    平均耗时 {avg_s:.0f}s")
    print("=" * 66)

    if passed < total:
        print("\n没过的：")
        for o in outcomes:
            if not o.ok:
                print(f"  {o.name}")
                print(f"    {o.detail or o.summary}")

    if args.json:
        Path(args.json).write_text(json.dumps({
            "model": who, "effort": args.effort,
            "passed": passed, "total": total,
            "avg_turns": round(avg_t, 1), "avg_seconds": round(avg_s, 1),
            "outcomes": [o.__dict__ for o in outcomes],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写入 {args.json}")

    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="编码能力基准")
    ap.add_argument("--selftest", action="store_true",
                    help="只验判分逻辑，不调模型")
    ap.add_argument("--effort", default="max", choices=["fast", "normal", "max"])
    ap.add_argument("--only", default="", help="只跑名字含这个词的任务")
    ap.add_argument("--json", default="", help="把结果写到这个 json 文件")
    args = ap.parse_args()

    if args.selftest:
        return _selftest()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
