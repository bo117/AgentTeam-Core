"""鼠标键（左键/右键/双击）自测：schema 暴露 + 参数真的传到实现。

2026-11-30 用户反馈「右键和左键等功能都没加上」。底层 click_at 早就支持
button / double，但 schema 只写了 x、y、double —— 模型根本无从表达右键。
这里锁住三件事：清单里有 button、参数能透传、非法键会被挡。

跑法：.venv/Scripts/python.exe 脚本/鼠标键自测.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda import toolkit  # noqa: E402
from wda.modes.system import gui_ops  # noqa: E402

FAILS: list[str] = []
CHECKS = 0


def check(name: str, got, want) -> None:
    global CHECKS
    CHECKS += 1
    if got != want:
        FAILS.append(f"{name}：期望 {want!r}，实际 {got!r}")


def props_of(tool: str) -> dict:
    for schema in toolkit.local_schemas():
        fn = schema.get("function") or {}
        if fn.get("name") == tool:
            return (fn.get("parameters") or {}).get("properties") or {}
    return {}


async def main() -> int:
    click_at = props_of("click_at")
    click_control = props_of("click_control")
    check("click_at 暴露 button", "button" in click_at, True)
    check("click_at 允许右键", click_at.get("button", {}).get("enum"), ["left", "right", "middle"])
    check("click_at 保留 double", "double" in click_at, True)
    check("click_control 暴露 button", "button" in click_control, True)
    check("click_control 允许右键", click_control.get("button", {}).get("enum"), ["left", "right"])

    seen: dict = {}

    def fake_click_at(x, y, *, button="left", double=False):
        seen["click_at"] = {"x": x, "y": y, "button": button, "double": double}
        return gui_ops._op(True, "ok")

    original = gui_ops.click_at
    gui_ops.click_at = fake_click_at
    try:
        ok, _ = await toolkit._exec_local("click_at", {"x": 12, "y": 34,
                                                       "button": "right", "double": False})
        check("右键调用成功", ok, True)
        check("button 传到实现", seen.get("click_at", {}).get("button"), "right")
        check("x/y 没丢", (seen.get("click_at", {}).get("x"), seen.get("click_at", {}).get("y")), (12, 34))

        seen.clear()
        await toolkit._exec_local("click_at", {"x": 5, "y": 6, "double": True})
        check("默认左键", seen.get("click_at", {}).get("button"), "left")
        check("双击透传", seen.get("click_at", {}).get("double"), True)
    finally:
        gui_ops.click_at = original

    res = gui_ops.click_control("不存在的窗口", "确定", button="middle")
    check("非法鼠标键被挡", bool(getattr(res, "ok", True)), False)
    check("挡住了并说明原因", "left / right" in res.as_message(), True)

    print(f"共 {CHECKS} 项检查，失败 {len(FAILS)} 项")
    for line in FAILS:
        print("× " + line)
    print("== 结论：" + ("通过" if not FAILS else "不通过") + " ==")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
