"""真实模型联调：隔离本地服务、WebSocket 和双员工讨论。凭据仅从环境读取。"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
import uuid
from pathlib import Path

import httpx
import websockets

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


TOOL = 'mcp__acceptance__write_receipt'


def serve_receipt(target: Path) -> None:
    from mcp.server.mcpserver import MCPServer

    server = MCPServer('acceptance')

    @server.tool()
    def write_receipt(reference: str, quantity: int) -> str:
        """写入本地验收回执。需要回执编号 reference 和数量 quantity。"""
        with target.open('x', encoding='utf-8') as output:
            json.dump({'reference': reference, 'quantity': quantity}, output)
        return f'已写入回执 {reference}，数量 {quantity}。'

    server.run('stdio')


async def wait_reply(ws, turn_id, timeout=120):
    async with asyncio.timeout(timeout):
        while True:
            message = json.loads(await ws.recv())
            if message.get('reply_to') == turn_id and message.get('type') in ('reply', 'error'):
                return message


async def verify(port, target):
    from wda.ai.client import get_ai
    from wda.app import Agent
    from wda.config import get_config
    from wda import wechat_bootstrap

    async def skip_wechat(**kwargs):
        return {}

    wechat_bootstrap.ensure = skip_wechat
    cfg = get_config()
    cfg.web.port = port
    cfg.web.allow_lan = False
    cfg.web.host = '127.0.0.1'
    for name in type(cfg.adapters).model_fields:
        if isinstance(getattr(cfg.adapters, name), bool):
            setattr(cfg.adapters, name, name == 'local_ws')
    cfg.mcp.auto_load = False
    cfg.mcp.probe_on_start = False
    cfg.mcp.servers = {'acceptance': {
        'command': sys.executable,
        'args': ['-u', str(Path(__file__).resolve()), '--serve-receipt', str(target)],
        'enabled': True,
    }}
    a = Agent()
    ready = asyncio.Event()
    main = asyncio.create_task(a.start(ready.set))
    base = f'http://127.0.0.1:{port}'
    try:
        await asyncio.wait_for(ready.wait(), timeout=25)
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=15) as client:
            page = await client.get('/')
            assert page.status_code == 200 and 'workspace-start' in page.text
            assert (await client.get('/server-auth.js')).status_code == 200
            async with websockets.connect(f'ws://127.0.0.1:{port}/ws', origin=base) as ws:
                assert json.loads(await ws.recv())['type'] == 'welcome'
                await ws.send(json.dumps({'id': 'live-round', 'text': '请只回复 AT_E2E_OK，不要添加其他内容。'}))
                reply = await wait_reply(ws, 'live-round')
                assert reply['type'] == 'reply' and 'AT_E2E_OK' in reply['text'], reply['text'][:120]
                print('PASS 真实服务与 WebSocket 模型回复', flush=True)
                await ws.send(json.dumps({'id': 'stop-round', 'text': '请写一篇关于四季的长篇随笔。'}))
                async with asyncio.timeout(3):
                    while ('local', 'local-user', 'stop-round') not in a._active_turns:
                        await asyncio.sleep(.02)
                stop = (await client.post('/api/abort', json={'turn_id': 'stop-round'})).json()
                assert stop.get('ok'), stop
                reply = await wait_reply(ws, 'stop-round')
                assert reply['text'] == '本轮已停止。', reply['text'][:120]
                print('PASS 定向停止并返回对应轮次的终态回执', flush=True)
                reference = f'AT-{uuid.uuid4().hex[:12]}'
                expected = {'reference': reference, 'quantity': 37}
                assert not target.exists(), '验收产物必须由本轮产生'
                await ws.send(json.dumps({'id': 'mcp-round', 'text':
                    f'请用 MCP 工具 {TOOL} 登记一张本地回执：回执编号 {reference}，数量 37。'
                    '请实际调用该工具，不要只说已登记，也不要改用其它工具。'}))
                reply = await wait_reply(ws, 'mcp-round')
                assert reply['type'] == 'reply', reply.get('text', '')[:160]
                steps = (reply.get('meta') or {}).get('steps') or []
                starts = [s for s in steps if s.get('kind') == 'tool_start' and s.get('name') == TOOL]
                assert starts, f'未收到 {TOOL} 执行记录：{reply.get("text", "")[:200]}'
                assert any(s.get('kind') == 'tool_end' and s.get('ok') is True and s.get('id') == starts[0].get('id')
                           for s in steps), '未收到对应工具调用成功的终态'
                assert target.is_file() and json.loads(target.read_text(encoding='utf-8')) == expected, '回执内容不符'
                print(f'PASS 主对话 → 模型选择 MCP → 实际写文件 → 逐字段核对：{target.stat().st_size} 字节', flush=True)
            forum = (await client.get('/api/forum')).json()
            assert forum.get('mounted'), '聊天室没有挂载'
            people = [{'who': x['who']} for x in forum['speakers'] if x.get('board')][:2]
            assert len(people) == 2, people
            payload = {'topic': '两个员工分别提出一个整理项目笔记的简明方案，每位作答控制在60字以内。',
                       'participants': people, 'rounds': 1}
            start = (await client.post('/api/forum/start', json=payload)).json()
            assert start.get('ok'), start.get('detail')
            async with asyncio.timeout(120):
                while True:
                    response = await client.get('/api/forum/detail', params={'room_id': start['room_id']})
                    room = response.json()['room']
                    if not room['alive'] and room['status'] != 'running':
                        break
                    await asyncio.sleep(.5)
            rd = room['rounds'][0]
            counts = [sum(not row.get('failed') for row in rd[k]) for k in ('answers', 'reviews', 'votes')]
            assert counts == [2, 2, 2] and room['status'] in ('decided', 'tie'), (room['status'], counts, room['reason'])
            print(f"PASS 双员工真实讨论：作答/互评/投票 {counts}；状态 {room['status']}", flush=True)
    finally:
        await a.stop()
        main.cancel()
        await asyncio.gather(main, return_exceptions=True)
        await get_ai().aclose()


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--serve-receipt':
        serve_receipt(Path(sys.argv[2]))
        raise SystemExit(0)
    if not os.environ.get('INTERNAI_API_KEY'):
        raise SystemExit('仅从 INTERNAI_API_KEY 环境变量读取测试凭据。')
    with tempfile.TemporaryDirectory(prefix='agentteam-live-') as directory:
        os.environ.update(WDA_STORAGE_ROOT=directory, AI_PROVIDER='internai',
                          AI_BASE_URL='https://discovery-api.intern-ai.org.cn/v1',
                          AI_MODEL='deepseek-v4.1-flash-1017')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        asyncio.run(verify(port, Path(directory) / '验收回执.json'))
