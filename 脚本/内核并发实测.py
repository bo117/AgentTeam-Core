# -*- coding: utf-8 -*-
"""内核并发实测：让 harness 真写代码，而不是嘴上说能跑。

要回答的问题（用户 2026-11-18）：
    「harness 是单核内核，部署到多人协作（多数字员工）的 Agent 上，
      真能不能跑通？质量会不会掉？」

所以这里不看"它说它做了"，只看磁盘和退出码：

  实验 A（并发）：3 个独立会话，各在自己的目录里写代码 + 跑测试
      -> 成功几个？各自耗时？有没有写串目录？
  实验 B（单核串行）：同一个会话连续做 3 个任务
      -> 后面的任务还记不记得自己的目录？会不会把前面的产物搞坏？

判定标准全部是外部可验证的：文件存在 + 测试进程退出码 0。
模型自己说"完成了"不算。

    .venv/Scripts/python.exe 脚本/内核并发实测.py [--n 3] [--keep]
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.config import get_config  # noqa: E402
from wda.kernel_dsh import DSHBackend  # noqa: E402

OUT = ROOT / "outputs" / "内核实测"
PY = str(Path(sys.executable))

TASKS = [
    {
        "name": "加法模块",
        "files": ["add.py", "test_add.py"],
        "prompt": (
            "在当前目录完成一个最小 Python 模块，不要问我任何问题：\n"
            "1. 创建 add.py，实现 add(a, b)，支持整数和浮点，返回和；\n"
            "2. 创建 test_add.py，用 assert 覆盖 add(1,2)==3、add(-1,1)==0、add(1.5,2.5)==4.0；\n"
            "3. 用 `{py} test_add.py` 运行，必须退出码 0；\n"
            "4. 只在这两个文件里工作，不要动其它目录。\n"
            "做完用一句话说明你创建了哪些文件、测试是否通过。"
        ),
        "test": "test_add.py",
    },
    {
        "name": "键值解析",
        "files": ["parse_kv.py", "test_kv.py"],
        "prompt": (
            "在当前目录完成一个最小 Python 模块，不要问我任何问题：\n"
            "1. 创建 parse_kv.py，实现 parse_kv(text)，把 'a=1;b=2' 解析成 dict，"
            "值能转 int 就转 int，否则保留字符串；空串返回空 dict；\n"
            "2. 创建 test_kv.py，用 assert 覆盖 'a=1;b=2'、'x=hello'、'' 三种情况；\n"
            "3. 用 `{py} test_kv.py` 运行，必须退出码 0；\n"
            "4. 只在这两个文件里工作。\n"
            "做完用一句话说明结果。"
        ),
        "test": "test_kv.py",
    },
    {
        "name": "文件名清洗",
        "files": ["slug.py", "test_slug.py"],
        "prompt": (
            "在当前目录完成一个最小 Python 模块，不要问我任何问题：\n"
            "1. 创建 slug.py，实现 slugify(text)：转小写、空格和下划线变连字符、"
            "去掉除字母数字连字符以外的字符、合并连续连字符、去首尾连字符；\n"
            "2. 创建 test_slug.py，用 assert 覆盖 'Hello World'、'a__b'、'  多余 空格 ' 三种输入；\n"
            "3. 用 `{py} test_slug.py` 运行，必须退出码 0；\n"
            "4. 只在这两个文件里工作。\n"
            "做完用一句话说明结果。"
        ),
        "test": "test_slug.py",
    },
]


def _prepare(base: Path, task: dict) -> Path:
    work = base / task["name"]
    work.mkdir(parents=True, exist_ok=True)
    (work / "任务.md").write_text(task["prompt"].format(py=PY), encoding="utf-8")
    return work


def _verify(work: Path, task: dict) -> dict:
    files_ok = all((work / name).is_file() for name in task["files"])
    code = -1
    output = ""
    if (work / task["test"]).is_file():
        try:
            done = subprocess.run(
                [PY, task["test"]], cwd=str(work),
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=60,
            )
            code = done.returncode
            output = (done.stdout + done.stderr)[-800:]
        except subprocess.TimeoutExpired:
            code = -9
            output = "测试进程超时"
    # 目录污染：只允许任务声明的文件 + 任务说明 + __pycache__
    extra = sorted(
        p.name for p in work.iterdir()
        if p.is_file() and p.name not in set(task["files"]) | {"任务.md"}
    )
    return {
        "files_ok": files_ok,
        "test_code": code,
        "test_output": output,
        "extra_files": extra,
        "pass": files_ok and code == 0,
    }


async def _one(work: Path, task: dict, api_key: str) -> dict:
    started = time.perf_counter()
    steps: list[str] = []
    backend = DSHBackend(
        api_key=api_key, cwd=str(work),
        on_step=lambda s: steps.append(str(s)[:80]),
    )
    try:
        ok, answer, meta = await backend.ask(
            task["prompt"].format(py=PY), timeout=420.0
        )
    except Exception as exc:  # noqa: BLE001
        ok, answer, meta = False, f"{type(exc).__name__}: {exc}", {}
    finally:
        await backend.close()
    elapsed = time.perf_counter() - started
    verdict = _verify(work, task)
    return {
        "task": task["name"],
        "ok": bool(ok),
        "elapsed": round(elapsed, 1),
        "answer": str(answer)[:300],
        "meta": meta,
        "steps": steps[:6],
        **verdict,
    }


async def experiment_parallel(base: Path, n: int, api_key: str) -> dict:
    print(f"\n[A] 并发 {n} 个会话（模拟 {n} 个数字员工同时干活）")
    works = [_prepare(base / "并发", TASKS[i]) for i in range(n)]
    started = time.perf_counter()
    rows = await asyncio.gather(*[
        _one(work, TASKS[i], api_key) for i, work in enumerate(works)
    ])
    wall = time.perf_counter() - started
    for row in rows:
        print(f"    {row['task']}：{'通过' if row['pass'] else '没通过'}　"
              f"{row['elapsed']}s　测试码 {row['test_code']}"
              + (f"　多余文件 {row['extra_files']}" if row["extra_files"] else ""))
    return {
        "mode": "parallel",
        "n": n,
        "wall": round(wall, 1),
        "pass": sum(1 for r in rows if r["pass"]),
        "rows": rows,
    }


async def experiment_serial(base: Path, n: int, api_key: str) -> dict:
    print(f"\n[B] 单会话串行 {n} 个任务（同一个「员工」连着干）")
    work = base / "串行"
    work.mkdir(parents=True, exist_ok=True)
    backend = DSHBackend(api_key=api_key, cwd=str(work))
    rows = []
    try:
        for i in range(n):
            task = TASKS[i]
            started = time.perf_counter()
            ok, answer, meta = await backend.ask(task["prompt"].format(py=PY), timeout=420.0)
            elapsed = time.perf_counter() - started
            verdict = _verify(work, task)
            row = {
                "task": task["name"], "ok": bool(ok),
                "elapsed": round(elapsed, 1), "answer": str(answer)[:300],
                "meta": meta, **verdict,
            }
            rows.append(row)
            print(f"    {task['name']}：{'通过' if row['pass'] else '没通过'}　"
                  f"{row['elapsed']}s　测试码 {row['test_code']}")
    finally:
        await backend.close()
    return {
        "mode": "serial_same_session",
        "n": n,
        "pass": sum(1 for r in rows if r["pass"]),
        "rows": rows,
    }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=3)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()

    cfg = get_config()
    api_key = str(getattr(cfg.ai, "api_key", "") or "")
    if str(getattr(cfg.ai, "provider", "")).lower() != "deepseek" or not api_key:
        print("需要 provider=deepseek 且配置了可用的 api_key，先配好再跑。")
        return 2

    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = OUT / stamp
    base.mkdir(parents=True, exist_ok=True)
    print("=" * 68)
    print(f"内核并发实测　输出：{base}")
    print("=" * 68)

    results = []
    results.append(await experiment_parallel(base, args.n, api_key))
    results.append(await experiment_serial(base, args.n, api_key))

    report = {
        "at": stamp,
        "model_default": "deepseek-v4-flash",
        "python": PY,
        "results": results,
    }
    (base / "结果.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n" + "=" * 68)
    for res in results:
        print(f"{res['mode']}：{res['pass']}/{res['n']} 通过"
              + (f"　总耗时 {res['wall']}s" if res.get("wall") else ""))
    print(f"明细：{base / '结果.json'}")

    if not args.keep and all(r["pass"] == r["n"] for r in results):
        # 全过就清掉临时工作区，只留结果
        for child in list(base.iterdir()):
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
        print("（全部通过，临时工作区已清理，只留结果.json）")
    return 0 if all(r["pass"] == r["n"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
