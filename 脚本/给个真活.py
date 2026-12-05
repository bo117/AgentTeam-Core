"""给它一个真活，看它真写 —— 通过真实 WebSocket，全程留痕

## 为什么不用现成的演练脚本

``脚本/代码演练.py`` 用的是**假模型**，跑的是引擎的编排逻辑。
那证明不了「模型能不能真写出一个能跑的东西」——
**编排对了、模型不行，最终结果还是不行。**

用户 2026-10-16 的原话：
「测试是没有用的。自己让他去写一个代码，哪怕只是'提壶起'这种较为简单的也可」

所以这个脚本走完整链路：
真实服务 → 真实 WebSocket → 真实模型 → 真实文件写盘。

## 为什么结果写文件而不是打屏

跑一次代码任务要 1-5 分钟，而管道缓冲区满了会被 SIGTERM
（踩过：``脚本/代码自测.py | tail`` 连续两次被杀，
重定向到文件后跑出 200/200 通过、退出码 0）。
**长任务一律落文件再读。**

## 跑法

    .venv/Scripts/python 脚本/给个真活.py "要它做的事"
    .venv/Scripts/python 脚本/给个真活.py            # 用内置默认任务
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "数据" / "日志" / "给个真活.log"

DEFAULT_TASK = (
    "写一个提壶倒水的小游戏，单文件 HTML，存成 index.html。\n"
    "要求：鼠标按住并拖动上方水壶可以倾斜倒水，水流是一条连续的曲线；"
    "下方有个杯子，倒进的水会积起来，到杯子上的刻度线就赢了，赢了显示提示。\n"
    "画面干净，像素风，不要用图片。"
)


async def run(task: str, uid: str = "local-user",
              timeout: float = 600.0) -> int:
    try:
        import websockets
    except ImportError:
        print("缺 websockets，先装：pip install websockets")
        return 2

    out: list[str] = []
    t0 = time.time()

    def emit(s: str) -> None:
        out.append(s)
        print(s, flush=True)

    try:
        async with websockets.connect(
                f"ws://127.0.0.1:8848/ws?uid={uid}") as ws:
            await ws.send(json.dumps({"uid": uid}))
            await ws.recv()                       # welcome
            emit("=" * 62)
            emit("给AgentTeam的活：")
            for ln in task.splitlines():
                emit("  " + ln)
            emit("=" * 62)

            await ws.send(json.dumps({"text": task, "id": "jug-live-1"}))

            # >> 按 id 认自己的轮<<
            # 一轮可能慢到几十秒，期间别的推送会进来
            # （定时任务、其他连接的回执）。
            # 只认 ``reply_to == 自己的 id``，迟到的回复赖不到别人头上。
            seen: set[tuple] = set()
            while time.time() - t0 < timeout:
                try:
                    raw = await asyncio.wait_for(ws.recv(),
                                                 timeout=timeout - (time.time() - t0))
                except asyncio.TimeoutError:
                    emit(f"[{time.time() - t0:5.1f}s] 等超时了")
                    break
                d = json.loads(raw)
                kind = d.get("kind") or d.get("type") or ""
                rid = str(d.get("reply_to") or "")
                txt = (d.get("text") or d.get("content") or "")
                nm = d.get("name") or d.get("title") or d.get("step") or ""
                el = time.time() - t0

                if kind == "reply":
                    if rid and rid != "jug-live-1":
                        continue          # 不是我们那一轮
                    emit("")
                    emit(f"[{el:5.1f}s] ===== 最终回复 =====")
                    for ln in txt.splitlines():
                        emit("  " + ln)
                    break
                if kind == "error":
                    emit(f"[{el:5.1f}s] 出错：{txt[:300]}")
                    break

                # 过程事件：去重（同一个 step 会推好几次进度）
                key = (kind, str(nm), txt[:40])
                if key in seen:
                    continue
                seen.add(key)
                emit(f"[{el:5.1f}s] {kind:<9} {(nm + ' ') if nm else ''}{txt[:78]}")
    except OSError as exc:
        emit(f"连不上服务：{exc}")
        emit("先跑：.venv/Scripts/python 启动.py --serve")
        return 2

    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOG.write_text("\n".join(out), encoding="utf-8")
    emit("")
    emit(f"日志：{LOG}")
    return 0


if __name__ == "__main__":
    task = " ".join(sys.argv[1:]).strip() or DEFAULT_TASK
    sys.exit(asyncio.run(run(task)))
