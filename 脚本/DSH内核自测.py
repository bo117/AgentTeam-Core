# -*- coding: utf-8 -*-
"""DSH 内核自测：确认「内核可以直接搬」不是一句口号。

验三件事（每一件都必须是真进程、真协议）：

  1. 找得到 DSH 运行时与 node
  2. initialize 真的返回 deepseek-harness-acp
  3. session/new 真的给出 sessionId 和可选模型
  4. session/close + 进程退出，不留孤儿

没配模型 Key 也能跑完以上全部 —— 它们不需要调模型。
真发 prompt 需要账号，本脚本**不假装**能跑；那一步单独用 --prompt 试，
失败会如实打印 DSH 的原话。

    .venv/Scripts/python.exe 脚本/DSH内核自测.py [--prompt 你好]
"""
from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda.kernel_dsh import DSHClient, find_dsh_home, find_node  # noqa: E402

PASS = 0
FAIL = 0
SKIP = 0
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  通过  {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  失败  {name}" + (f" —— {detail}" if detail else ""))


def skip(name: str, why: str) -> None:
    global SKIP
    SKIP += 1
    print(f"  跳过  {name} —— {why}")


async def main() -> int:
    print("=" * 66)
    print("  DSH 内核自测（ACP：initialize / session-new / close）")
    print("=" * 66)

    print("\n[1] 定位运行时")
    home = find_dsh_home()
    node = find_node()
    if home is None:
        skip("找到 DSH 运行时",
             "本机没有解包后的 DSH（可用 WDA_DSH_HOME 指定目录）")
        print("\n结论：当前环境无法验证内核替换；native 内核照常工作。")
        return 0
    check("找到 DSH 运行时", True)
    print(f"        {home}")
    check("找到 node", bool(node), "装 Node.js 之后再来")
    if not node:
        return 1
    print(f"        {node}")

    print("\n[2] 真起进程 + 握手")
    client = DSHClient()
    status = await client.start()
    try:
        check("握手成功", status.ok, status.detail)
        if status.ok:
            check("是对面那套 harness", status.agent == "deepseek-harness-acp",
                  status.agent)
            print(f"        agent={status.agent} version={status.version}")

        print("\n[3] 建会话（工作目录=本项目）")
        if not status.ok:
            skip("建会话", "握手没成功")
        else:
            try:
                sid = await client.new_session(ROOT)
                check("拿到 sessionId", bool(sid), sid)
                print(f"        sessionId={sid}")
                check("返回可选模型", bool(status.models),
                      "没有 configOptions.model")
                if status.models:
                    print("        可选：" + "、".join(status.models[:4]))
                await client.close_session(sid)
                check("能正常关会话", True)
            except Exception as exc:  # noqa: BLE001
                check("建会话", False, f"{type(exc).__name__}: {exc}")

        if "--prompt" in sys.argv:
            text = sys.argv[sys.argv.index("--prompt") + 1]
            print(f"\n[4] 真发一轮（需要模型凭据）：{text[:30]}")
            try:
                sid = await client.new_session(ROOT)
                result = await client.prompt(sid, text)
                check("prompt 有返回", bool(result), repr(result)[:200])
                print("        " + repr(result)[:300])
            except Exception as exc:  # noqa: BLE001
                # 没配 Key 时这里会失败 —— 如实报，不粉饰
                skip("prompt", f"{type(exc).__name__}: {exc}")
    finally:
        await client.stop()

    print("\n[5] 进程收尾")
    proc = getattr(client, "_proc", None)
    check("子进程已退出（不留孤儿）", proc is None)

    print("\n" + "=" * 66)
    total = PASS + FAIL
    print(f"结果：通过 {PASS} / {total}，失败 {FAIL}，跳过 {SKIP}")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
    print("=" * 66)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
