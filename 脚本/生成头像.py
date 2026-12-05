#!/usr/bin/env python
"""生成 Agent 的头像 PNG。

为什么要脚本生成而不是丢一张图
------------------------------
1. **可复现**：什么时候想改颜色/形状，改几行参数重跑就行，不用找原图
2. **尺寸成套**：微信头像要 640、聊天列表缩略图要 64，一次出全套
3. **无水印**：这是代码画出来的，不是 AI 生成的位图
4. **和界面一致**：和 wda/web/avatar.svg 用同一套坐标，改一个要同步改另一个

图形是终端提示符 `>_`，理由见 wda/web/avatar.svg 的注释。

用法：
    .venv\\Scripts\\python 脚本\\生成头像.py
    .venv\\Scripts\\python 脚本\\生成头像.py --out 某个目录 --size 1024

产出（默认写到 素材/头像/）：
    avatar-640.png   微信头像（上传用这个）
    avatar-256.png   聊天列表 / 群成员缩略图
    avatar-64.png    小尺寸核对用
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ---------------------------------------------------------------- 设计参数
# 与 wda/web/avatar.svg 的 viewBox 0 0 64 64 一一对应。
# 改这里必须同步改 SVG，反之亦然。

CANVAS = 64.0
CORNER_RATIO = 14 / 64          # 圆角半径占边长比例
BG = (0x1F, 0x4E, 0x79, 255)    # 强调蓝，与界面 --accent 同色
FG = (0xFF, 0xFF, 0xFF, 255)    # 白
STROKE = 6.4 / 64               # 提示符笔画粗细占比

#: 提示符折线的三个顶点（viewBox 坐标）
CHEVRON = ((17.0, 19.0), (30.5, 32.0), (17.0, 45.0))

#: 光标方块
CURSOR = (35.5, 40.4, 13.0, 5.6, 1.6)

#: 超采样倍数。先在 4 倍尺寸上画再缩，边缘才不会有锯齿。
SS = 4


def draw(size: int):
    from PIL import Image, ImageDraw

    s = size * SS
    k = s / CANVAS  # viewBox 坐标 -> 像素

    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # --- 底板
    d.rounded_rectangle(
        [0, 0, s - 1, s - 1],
        radius=max(1, int(CANVAS * CORNER_RATIO * k)),
        fill=BG,
    )

    # --- 提示符 >
    pts = [(x * k, y * k) for x, y in CHEVRON]
    width = max(1, int(STROKE * CANVAS * k))
    d.line(pts, fill=FG, joint="curve", width=width)
    # line 的端点默认是平的，手动补两个圆头，才是 stroke-linecap="round" 的效果
    r = width / 2.0
    for x, y in (pts[0], pts[-1]):
        d.ellipse([x - r, y - r, x + r, y + r], fill=FG)

    # --- 光标
    cx, cy, cw, ch, cr = CURSOR
    d.rounded_rectangle(
        [cx * k, cy * k, (cx + cw) * k, (cy + ch) * k],
        radius=max(1, int(cr * k)),
        fill=FG,
    )

    return img.resize((size, size), Image.LANCZOS)


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="生成头像.py",
        description="生成 Agent 头像 PNG",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--out", default=str(ROOT / "素材" / "头像"),
                    help="输出目录，默认 素材/头像")
    ap.add_argument("--size", type=int, action="append",
                    help="额外指定尺寸，可重复；不给就用默认三档")
    args = ap.parse_args()

    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        print("需要 Pillow。执行：.venv\\Scripts\\pip install Pillow")
        return 1

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    sizes = args.size or [640, 256, 64]
    sizes = sorted(set(sizes), reverse=True)

    print(f"输出目录  {out_dir}")
    for size in sizes:
        if size < 16 or size > 4096:
            print(f"  跳过 {size}（合理范围 16~4096）")
            continue
        img = draw(size)
        path = out_dir / f"avatar-{size}.png"
        img.save(path, "PNG", optimize=True)
        print(f"  {path.name:<18} {size}×{size}   {path.stat().st_size / 1024:.1f}KB")

    print()
    print("微信头像用 avatar-640.png：")
    print("  1. 用一个**单独的微信号**作为 Agent（它才有自己的身份）")
    print("  2. 在微信里把这张图设成该账号的头像")
    print("  3. 主号加它为好友，然后跟它说话")
    print()
    print("详细步骤见 docs/06-路线图.md 的「第一阶段」")
    return 0


if __name__ == "__main__":
    sys.exit(main())
