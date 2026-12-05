"""技能触发验收：装好的提示词技能能否在对话里生效。

判据不是「回复里提到了周报」，而是**按技能正文的结构输出**（三段标题）。
"""
import asyncio
import json

import websockets


async def main() -> None:
    async with websockets.connect("ws://127.0.0.1:8848/ws?uid=skill-check", max_size=None) as ws:
        await asyncio.wait_for(ws.recv(), 10)
        await ws.send(json.dumps({
            "id": "skill-1",
            "text": "帮我写周报：今天修好了技能市场的安装，还补了执行详情面板",
            "session_id": "",
            "meta": {},
        }))
        while True:
            raw = await asyncio.wait_for(ws.recv(), 180)
            msg = json.loads(raw)
            if msg.get("type") in ("reply", "error"):
                text = str(msg.get("text") or "")
                print(text[:800])
                checks = {
                    "本周完成": "本周完成" in text,
                    "风险": "风险" in text,
                    "下周": "下周" in text,
                }
                print("\nSTRUCT:", checks)
                break


asyncio.run(main())
