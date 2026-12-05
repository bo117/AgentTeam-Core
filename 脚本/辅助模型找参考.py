"""辅助模型（DeepSeek-V4.1 flash）只负责列参考与截图指令，不做视觉评价。

分工：本脚本让辅助模型输出「去哪找、看哪些区域、怎么截」；
截图由本机无头浏览器执行，最后由主助手看图并决定改法。

凭据只从用户已授权的会话记录里取，不打印、不写盘。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRANSCRIPT = Path(r'C:/Users/Administrator/.workbuddy/projects/d-新建文件夹 (5)/dd661ff9-7b25-4520-b949-798dcd8493de.jsonl')
OUT = ROOT / 'outputs' / '辅助模型视觉参考.json'


def pick_key() -> str:
    keys: set[str] = set()
    for line in TRANSCRIPT.open(encoding='utf-8'):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get('role') != 'user':
            continue
        keys.update(re.findall(r'sk-57b75d2c[0-9a-f]{56}(?![0-9a-f])', str(rec.get('content', ''))))
    if len(keys) != 1:
        raise SystemExit('无法唯一确定已授权的测试密钥')
    return keys.pop()


# 必须在导入 wda 之前设置，否则配置层已经把空密钥缓存住了。
os.environ['INTERNAI_API_KEY'] = pick_key()
sys.path.insert(0, str(ROOT))

PROMPT = """你是界面参考搜集助手，只负责给出「去哪找、看哪块、怎么截」，不评价图片好不好看。

背景：要做一个桌面端多智能体工作台（左侧导航栏 + 中间对话/任务 + 右侧详情面板）。
现在的问题是图标有明显的「AI 生成味」，界面不像一个标准桌面生产力工具。

请给出 6 个可以公开访问、页面稳定、能截到真实产品界面的参考目标，要求：
1. 全部是标准生产力工具的真实界面或官方设计系统，不是聊天类产品、不是营销落地页；
2. 每个目标写明：name、url、为什么值得参考（要看它的哪一部分）、capture_hint（具体到「截哪个视口、页面滚到哪一块、要点是什么」）、
   watch（要观察图标形状/描边粗细/分隔线/按钮形态中的哪一项）；
3. 只给公开真实存在的 URL，不要编造路径；
4. 重点覆盖：活动栏图标、列表项、输入区与工具按钮、详情面板、分隔线与圆角。

输出严格 JSON 数组，不要多余文字。"""


async def main() -> None:
    from wda.ai import get_ai
    ai = get_ai()
    res = await ai.chat([{'role': 'user', 'content': PROMPT}],
                        temperature=0.0, max_tokens=4000, json_mode=True, thinking=False)
    text = res.text.strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = {'raw': text}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(data, ensure_ascii=False)[:2000])


if __name__ == '__main__':
    asyncio.run(main())
