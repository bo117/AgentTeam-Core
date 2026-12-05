"""工作流接口自测：真起本机 Agent，走真实 HTTP，不调模型。

验证的是接口与投递链路（保存 / 列表 / 重跑 / 删除），
执行环节用桩替换 —— 这一条测的不是模型会不会干活，而是
「点按这个跑」之后，指令确实以一条普通消息进入了同一个主管入口。

跑法：.venv/Scripts/python.exe 脚本/工作流接口自测.py
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TEST_STORAGE = tempfile.TemporaryDirectory(prefix="agentteam-workflow-")
os.environ.update(WDA_STORAGE_ROOT=TEST_STORAGE.name, WDA_SELFTEST="1")

import httpx  # noqa: E402
import websockets  # noqa: E402

from wda import config, wechat_bootstrap  # noqa: E402
from wda.app import Agent  # noqa: E402
from wda.config import get_config  # noqa: E402
from wda.ai.client import AIError, get_ai  # noqa: E402
from wda import toolkit  # noqa: E402
from wda.trace import active_receipt  # noqa: E402


async def receive_round(ws, turn_id: str):
    async with asyncio.timeout(10):
        while True:
            message = json.loads(await ws.recv())
            if message.get("reply_to") == turn_id:
                yield message
                if message["type"] in ("reply", "error"):
                    return

FAILS: list[str] = []
CHECKS = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if not ok:
        FAILS.append(f"{name}{('：' + detail) if detail else ''}")


BROWSER_CASE = r"""
const {chromium} = require(process.argv[2]);
const base = process.argv[3];
const known = new Set(JSON.parse(process.argv[4]));
(async () => {
  const workflows = async page => {
    const response = await page.request.get(base + '/api/workflows');
    if (!response.ok()) throw new Error(`读取工作流失败：${response.status()}`);
    return (await response.json()).items;
  };
  const waitFor = async (test, label) => {
    const until = Date.now() + 12000;
    while (Date.now() < until) {
      if (await test()) return;
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    throw new Error(`等待超时：${label}`);
  };
  const readForm = async form => {
    const serialSettings = {
      name: await form.getByLabel('工作流名称').inputValue(),
      company: await form.getByLabel('企业名称').inputValue(),
      context: await form.getByLabel('业务背景与口径').inputValue(),
      skill: await form.locator('input[value="周报生成"]').isChecked(),
      mode: await form.getByLabel('工具权限').inputValue(),
      read: await form.getByRole('checkbox', {name:'read_text_file', exact:true}).isChecked(),
      list: await form.getByRole('checkbox', {name:'list_dir', exact:true}).isChecked(),
    };
    return serialSettings;
  };
  let browser;
  try {
    browser = await chromium.launch({channel: 'msedge', headless: true});
    const page = await browser.newPage({viewport: {width: 1440, height: 1000}, locale: 'zh-CN'});
    page.setDefaultTimeout(12000);
    const errors = [];
    const protocol = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('websocket', ws => {
      ws.on('framesent', ({payload}) => protocol.push('发送 ' + String(payload).slice(0, 350)));
      ws.on('framereceived', ({payload}) => protocol.push('收到 ' + String(payload).slice(0, 350)));
    });
    try {
    await page.goto(base, {waitUntil: 'domcontentloaded'});
    await page.locator('#workspace-link[data-state=online]').waitFor({state:'attached'});
    const composer = page.getByRole('textbox', {name: '对话输入'});
    const send = page.locator('#send');
    await composer.fill('请作主管，用板块派活工具实际派 info 员工读取并核实资料编号，先审阅岗位交付，再汇报。');
    await send.click();
    const reply = page.locator('.entry.bot').filter({hasText: '主管回执：'}).last();
    await reply.getByText(/EVIDENCE-AT-471/).first().waitFor();
    await composer.fill('请把刚才的分工和验收整理成工作流。');
    await send.click();
    const workflowNav = page.locator('#nav-primary [data-view=workflows]');
    let before;
    await waitFor(async () => {
      const rows = await workflows(page);
      before = rows.find(w => !known.has(w.id));
      return Boolean(before);
    }, '从主对话创建工作流');
    await workflowNav.click();
    const card = page.locator('.wf-card').filter({has: page.getByText('浏览器闭环·供应链资料核验', {exact:true})});
    const original = page.locator('.wf-card').filter({has: page.getByText(before.name, {exact:true})});
    await original.getByRole('button', {name:'工作流设置'}).click();
    const form = page.getByRole('form', {name:'编辑工作流设置'});
    await form.getByLabel('工作流名称').fill('浏览器闭环·供应链资料核验');
    await form.getByLabel('企业名称').fill('验收企业');
    await form.getByLabel('业务背景与口径').fill('验收企业·只计入已确认订单');
    await form.locator('input[value="周报生成"]').check();
    await form.getByLabel('工具权限').selectOption('restrict');
    await form.getByRole('checkbox', {name:'read_text_file', exact:true}).check();
    await form.getByRole('button', {name:'保存设置'}).click();
    await page.getByText('已保存「浏览器闭环·供应链资料核验」的设置。', {exact:true}).waitFor();
    await page.reload({waitUntil:'domcontentloaded'});
    await workflowNav.click();
    await card.getByRole('button', {name:'工作流设置'}).click();
    const returned = await readForm(form);
    await form.getByLabel('企业名称').fill('不应保存的草稿');
    await form.getByRole('button', {name:'取消'}).click();
    await card.getByRole('button', {name:'工作流设置'}).click();
    const reopened = await readForm(form);
    await form.getByRole('button', {name:'取消'}).click();
    await card.getByRole('button', {name:'按这个跑'}).click();
    await page.getByText('工作流验收通过。', {exact:true}).waitFor();
    const receipt = page.locator('.entry.bot .execution-receipt').last();
    await receipt.locator('summary').click();
    const rendered = await receipt.innerText();
    await reply.getByText(/EVIDENCE-AT-472/).first().waitFor();
    const after = (await workflows(page)).find(w => w.id === before.id);
    if (errors.length) throw new Error(errors.join('\n'));
    console.log(JSON.stringify({before, after, returned, reopened, rendered}));
    } catch (error) {
      const messages = await page.locator('.entry, #workspace-link').allTextContents();
      throw new Error(`${error.message}\n界面：${JSON.stringify(messages.slice(-6)).slice(0, 1200)}\n通讯：${protocol.slice(-8).join('\n')}\n脚本错误：${errors.join('\n')}`);
    }
  } finally {
    if (browser) await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


async def verify_live_browser(base, known_ids, observed, marker, skill_name):
    """用本机 Edge 操作未注入替身的生产页面。替换模型，不替换 HTTP、WebSocket、派单或工具。"""
    from wda.trace import get_trace
    from wda.workflows import get_workflow

    npm = shutil.which('npm.cmd') if os.name == 'nt' else shutil.which('npm')
    node = shutil.which('node')
    if not npm or not node:
        raise RuntimeError('浏览器验收需要 Node.js 和已安装的 Playwright CLI')
    npm_args = ('cmd.exe', '/d', '/c', 'npm.cmd') if os.name == 'nt' else (npm,)
    proc = await asyncio.create_subprocess_exec(*npm_args, 'root', '-g', stdout=asyncio.subprocess.PIPE)
    npm_root, _ = await proc.communicate()
    module = Path(npm_root.decode().strip()) / '@playwright' / 'cli' / 'node_modules' / 'playwright'
    if proc.returncode or not module.is_dir():
        raise RuntimeError('未找到已安装的 Playwright 运行库')
    proc = await asyncio.create_subprocess_exec(node, '-', str(module), base, json.dumps(known_ids),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(BROWSER_CASE.encode('utf-8')), 115)
    except TimeoutError:
        proc.kill()
        await proc.communicate()
        raise
    if proc.returncode:
        raise AssertionError(stderr.decode('utf-8', 'replace'))
    result = json.loads(stdout.decode('utf-8'))
    before, after = result['before'], result['after']
    turn = after['runs'][-1]['turn_id']
    source = before['source_turn']
    trace = [row for row in get_trace().read() if row.get('turn_id') in (source, turn)]
    check('浏览器：主对话创建的模板来自已实际读文件的来源轮次', any(
        r.get('turn_id') == source and r.get('kind') == 'execution_tool_end' and r.get('tool') == 'read_text_file'
        and r.get('status') == 'ok' for r in trace))
    expected = {'name': '浏览器闭环·供应链资料核验', 'company': '验收企业', 'context': marker,
                'skill': True, 'mode': 'restrict', 'read': True, 'list': False}
    check('浏览器：保存后整页刷新重开时四项回填；取消不写入', result['returned'] == result['reopened'] == expected)
    check('浏览器：原模板步骤和来源不变，只有新一轮追加到磁盘历史',
          after == get_workflow(after['id']) and all(after[k] == before[k] for k in ('steps', 'verify', 'source_turn', 'source_session'))
          and after['runs'][:-1] == before.get('runs', []) and source != turn and after['runs'][-1]['passed'] is True)
    check('浏览器：岗位回执显示真实文件工具、耗时、通过审阅及岗位标识',
          all(t in result['rendered'] for t in ('info', 'read_text_file', '毫秒', '成功', '岗位审阅：1/1'))
          and any(r.get('turn_id') == turn and r.get('kind') == 'execution_tool_end' and r.get('tool') == 'read_text_file'
                  and r.get('status') == 'ok' for r in trace))
    check('浏览器：重跑主管和岗位收到已保存企业和技能、只暴露已勾选业务工具',
          all((entry := observed.get((turn, stage), (False, False, set())))[0] and entry[1]
              and 'read_text_file' in entry[2] and 'list_dir' not in entry[2] for stage in ('主管', '岗位'))
          and after['default_skills'] == [skill_name])


async def verify_live_workflow_settings(client, base, uid, session, *, gate, browser=False):
    """用固定模型应答跑真实主管、岗位工具和审阅，不替换执行器。"""
    from wda.ai.client import ChatResult
    from wda.skills import get_skills
    from wda.trace import get_trace
    from wda.workflows import get_workflow

    marker = "EVIDENCE-AT-471"
    company_marker = "验收企业·只计入已确认订单"
    skill_name = "周报生成"
    skill_marker = "结论先行，别先铺垫"
    fixture = Path(TEST_STORAGE.name) / "order-note.txt"
    fixture.write_text(marker, encoding="utf-8")
    get_config().storage.skills_dir = str(ROOT / "技能")
    get_skills(reload=True)
    observed = {}

    def call(name, args):
        return ChatResult('', tool_calls=[{'id': 'qa-step', 'name': name, 'args': args}])

    async def chat(self, messages, *, tools=None, **kwargs):
        last = str(messages[-1].get('content') or '')
        if '## 待审板块清单' in last:
            board = 'code' if '## 板块 code（' in last else 'info'
            return ChatResult(json.dumps({'boards': [{'board': board, 'pass': True,
                'criteria': [{'item': '有资料编号', 'pass': True}]}]}, ensure_ascii=False))
        receipt = active_receipt.get()
        if receipt is None:
            raise AssertionError('缺少本轮执行回执')
        turn = receipt.turn_id
        schemas = {tool['function']['name'] for tool in (tools or [])}
        system = str(messages[0].get('content') or '')
        inputs = [str(m.get('content') or '') for m in messages if m.get('role') == 'tool']
        stage = '主管' if 'domain.dispatch' in schemas else '岗位'
        observed[(turn, stage)] = (company_marker in system, skill_marker in system, schemas)
        if stage == '主管':
            if inputs:
                return ChatResult('主管回执：' + inputs[-1][:900])
            if turn == 'wf-settings-outside':
                return call('domain.dispatch', {'brief': '模板外板块验证', 'boards': [
                    {'board': 'doc', 'goal': '生成文稿', 'cwd': str(fixture.parent),
                     'tools': [], 'acceptance': ['有文稿']} ]})
            if turn == 'wf-settings-code':
                return call('domain.dispatch', {'brief': '代码岗位权限验证', 'boards': [
                    {'board': 'code', 'goal': '检查 Python 项目资料编号并汇报', 'cwd': str(fixture.parent),
                     'tools': ['read_text_file'], 'acceptance': ['有资料编号']} ]})
            return call('domain.dispatch', {'brief': '工作流设置验证', 'boards': [
                {'board': 'info', 'goal': '读取资料编号', 'cwd': str(fixture.parent),
                 'tools': ['read_text_file', 'list_dir'], 'acceptance': ['有资料编号']} ]})
        if not schemas:
            return ChatResult('本轮禁用业务工具，没有读取资料。')
        if not inputs:
            return call('read_text_file', {'path': fixture.as_posix()})
        if turn == 'wf-settings-deny' and len(inputs) == 1:
            return call('list_dir', {'path': fixture.parent.as_posix()})
        return ChatResult('岗位回报：' + inputs[0][:300])

    async def events(ws, turn, text):
        await ws.send(json.dumps({'id': turn, 'session_id': session['session_id'], 'text': text}, ensure_ascii=False))
        return [e async for e in receive_round(ws, turn)]

    async def run(ws, wf_id, turn, **extra):
        response = await client.post('/api/workflows/run', json={'id': wf_id, 'uid': uid,
            'session_id': session['session_id'], 'turn_id': turn, **extra})
        return response, [e async for e in receive_round(ws, turn)] if response.status_code == 200 else []

    with patch.object(type(get_ai()), 'chat', chat):
        async with websockets.connect(f'{base.replace("http:", "ws:")}/ws?uid={uid}', origin=base) as ws:
            await ws.recv()
            seed = (await events(ws, 'settings-source', '请作主管，只派 info 板块员工用工具读取并核实资料编号，先审阅岗位交付，再汇报。'))[-1]
            check('实际派单的来源轮次读到了测试资料', marker in seed.get('text', ''))
            saved_reply = (await events(ws, 'settings-save', '请把刚才的分工和验收整理成工作流。'))[-1]
            wf = saved_reply.get('meta', {}).get('workflow', {})
            check('从实际执行而非手写模板建立工作流', wf.get('source_turn') == 'settings-source')
            if not wf.get('id'):
                return
            wf_id = wf['id']
            first, baseline = await run(ws, wf_id, 'wf-settings-baseline')
            check('旧模板不设置也可重新执行', first.status_code == 200 and baseline[-1]['meta']['workflow_run']['passed'])
            before = get_workflow(wf_id)
            options = (await client.get('/api/workflows/settings', params={'id': wf_id})).json()
            check('设置候选来自真实技能库和本工作流步骤', skill_name in {s['id'] for s in options['skills']}
                  and options['tools'] == ['list_dir', 'read_text_file'])
            settings = {'id': wf_id, 'name': '供应链资料核验',
                        'company': {'name': '验收企业', 'context': company_marker},
                        'default_skills': [skill_name],
                        'permissions': {'mode': 'restrict', 'tools': ['read_text_file']}}
            for invalid in ({'name': ' '}, {'default_skills': ['不存在的技能']}, {'runs': []},
                            {'permissions': {'mode': 'restrict', 'tools': ['not-in-workflow']}}):
                rejected = await client.post('/api/workflows/update', json={'id': wf_id, **invalid})
                check(f'拒绝无效设置 {next(iter(invalid))} 且不改磁盘',
                      rejected.status_code == 400 and get_workflow(wf_id) == before)
            saved = await client.post('/api/workflows/update', json=settings)
            after = (await client.get('/api/workflows/settings', params={'id': wf_id})).json()['workflow']
            check('保存并重新打开，四项设置和磁盘内容一致', saved.status_code == 200
                  and all(after[k] == v for k, v in settings.items()) and after == get_workflow(wf_id))
            check('设置不重写步骤、验收、来源和历史', all(after.get(k) == before.get(k)
                  for k in ('steps', 'verify', 'source_turn', 'source_session', 'created_at', 'runs')))
            overwrite = await client.post('/api/workflows/save', json={**after, 'runs': []})
            check('旧保存接口不能覆盖已有模板', overwrite.status_code == 400 and get_workflow(wf_id) == after)
            good, events_ok = await run(ws, wf_id, 'wf-settings-allowed')
            check('设置重跑实际读取新一轮资料且审阅通过', good.status_code == 200 and bool(events_ok)
                  and events_ok[-1].get('meta', {}).get('workflow_run', {}).get('passed') is True
                  and marker in events_ok[-1].get('text', ''))
            for role in ('主管', '岗位'):
                company_seen, skill_seen, exposed = observed.get(('wf-settings-allowed', role), (False, False, set()))
                check(f'{role}真正收到企业信息和技能正文，只见当轮允许的业务工具', company_seen and skill_seen
                      and 'read_text_file' in exposed and 'list_dir' not in exposed)
            blocked, events_no = await run(ws, wf_id, 'wf-settings-deny',
                permissions={'mode': 'inherit'}, company={'name': '不得覆盖'}, default_skills=[])
            receipt = events_no[-1].get('meta', {}).get('execution', {}) if events_no else {}
            rows = {r['tool']: r for r in receipt.get('calls', [])}
            trace = [r for r in get_trace().read() if r.get('turn_id') == 'wf-settings-deny']
            check('直接请求不能放宽已保存限制，未勾选调用在执行前拒绝且落盘', blocked.status_code == 200
                  and rows.get('read_text_file', {}).get('status') == 'ok'
                  and rows.get('list_dir', {}).get('status') == 'blocked'
                  and any(r.get('kind') == 'execution_tool_end' and r.get('tool') == 'list_dir' and r.get('status') == 'blocked' for r in trace)
                  and events_no[-1]['meta']['workflow_run']['passed'] is False)
            check('通过与阻止分别记录，旧历史不变', (get_workflow(wf_id)['runs'][:-2] == before['runs'])
                  and [r['passed'] for r in get_workflow(wf_id)['runs'][-2:]] == [True, False])
            duplicate, _ = await run(ws, wf_id, 'wf-settings-allowed')
            check('已使用轮次编号不能再次投递', duplicate.status_code == 409)
            await client.post('/api/workflows/update', json={'id': wf_id, 'permissions': {'mode': 'restrict', 'tools': []}})
            _, none = await run(ws, wf_id, 'wf-settings-text-only')
            check('显式空权限不会退回默认工具', bool(none) and observed.get(('wf-settings-text-only', '岗位'), (0, 0, None))[-1] == set()
                  and not any(r['tool'] == 'read_text_file' for r in none[-1]['meta']['execution']['calls']))
            _, outside = await run(ws, wf_id, 'wf-settings-outside')
            final = outside[-1]
            check('模板外板块被拒绝且没有岗位调用或通过验收', '不属于当前工作流' in final.get('text', '')
                  and final['meta']['workflow_run']['passed'] is False
                  and not any(r.get('board') for r in final['meta']['execution']['calls']))
            pending = gate.require_confirm(session['key'], 'qa.inert', {'marker': 'original'}, '只用于测试的待确认记录',
                                           operation_id='unrelated-turn')
            try:
                _, held = await run(ws, wf_id, 'wf-settings-pending')
                final = held[-1]
                check('重跑不会消费旧确认，也不会启动模型或岗位', final['type'] == 'error'
                      and '待确认操作' in final['text'] and gate.peek_pending(session['key']) is pending
                      and not any(t == 'wf-settings-pending' for t, _ in observed)
                      and 'wf-settings-pending' not in [r['turn_id'] for r in get_workflow(wf_id)['runs'] if r['passed']])
            finally:
                gate.take(session['key'])
            await client.post('/api/workflows/delete', json={'id': wf_id})
            code_template = (await client.post('/api/workflows/save', json={
                'name': '代码岗位旧模板', 'steps': [{'no': 1, 'title': '检查项目资料', 'board': 'code',
                    'goal': '检查 Python 项目资料编号并汇报', 'tools': ['read_text_file'],
                    'acceptance': ['有资料编号']}], 'verify': ['有资料编号'],
            })).json()['workflow']
            _, code = await run(ws, code_template['id'], 'wf-settings-code')
            final = code[-1]
            check('继承权限的代码岗位用受控工具链实际读取并通过审阅',
                  final.get('meta', {}).get('workflow_run', {}).get('passed') is True and marker in final.get('text', '')
                  and {(r.get('board'), r.get('tool'), r.get('status')) for r in final['meta']['execution']['calls'] if r.get('board')}
                  == {('code', 'read_text_file', 'ok')})
            await client.post('/api/workflows/delete', json={'id': code_template['id']})
        if browser:
            ids = [r['id'] for r in (await client.get('/api/workflows')).json()['items']]
            # 浏览器来源轮读到旧值；第二轮由实际读取新值证明没有复用旧结果。
            original_chat = chat

            async def browser_chat(self, messages, **kwargs):
                receipt = active_receipt.get()
                if receipt is not None and receipt.turn_id.startswith('wf-') and fixture.read_text(encoding='utf-8') == marker:
                    fixture.write_text('EVIDENCE-AT-472', encoding='utf-8')
                return await original_chat(self, messages, **kwargs)

            with patch.object(type(get_ai()), 'chat', browser_chat):
                await verify_live_browser(base, ids, observed, company_marker, skill_name)


async def main(*, browser=False) -> int:
    isolated_config = Path(TEST_STORAGE.name) / "配置.yaml"
    with patch.object(config, "_find_config_file", return_value=isolated_config):
        return await _run_checks(browser=browser)


async def _run_checks(*, browser=False) -> int:
    async def skip_wechat(**kwargs):
        return {}

    wechat_bootstrap.ensure = skip_wechat
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cfg = get_config()
    cfg.web.port, cfg.web.host, cfg.web.allow_lan = port, "127.0.0.1", False
    for name in type(cfg.adapters).model_fields:
        if isinstance(getattr(cfg.adapters, name), bool):
            setattr(cfg.adapters, name, name == "local_ws")
    cfg.mcp.auto_load = cfg.mcp.probe_on_start = False
    cfg.mcp.servers = {}

    cfg.identity.primary_uid = "me"
    cfg.ai.hard_turn_timeout = 2

    async def health():
        return True, "测试替身，不连接服务商"

    real_tool_loop = toolkit.run_tool_loop
    mode = "pass"
    async def stub_tool_loop(_ai, messages, *, on_progress, **kwargs):
        receipt = active_receipt.get()
        assert receipt is not None
        await on_progress({"kind": "tool_start", "id": "local-read", "name": "read_text_file"})
        if mode in ("stop", "timeout"):
            await asyncio.Event().wait()
        await on_progress({"kind": "tool_end", "id": "local-read", "name": "read_text_file",
                           "ok": True, "ms": 17})
        receipt.review("batch", "info", 0, mode != "rework", "test")
        if mode == "rework":
            receipt.review("batch", "info", 1, True, "test")
        if mode != "missing":
            receipt.review("batch", "data", 0, True, "test")
        if mode == "provider-error":
            raise AIError("验收测试：主管最终回复失败")
        return "主管结果：测试替身。", ["read_text_file"]

    agent = Agent()
    ready = asyncio.Event()
    server = asyncio.create_task(agent.start(ready.set))
    base = f"http://127.0.0.1:{port}"
    created_id = ""

    try:
        await asyncio.wait_for(ready.wait(), timeout=30)
        patch_loop = patch.object(toolkit, "run_tool_loop", stub_tool_loop)
        patch_health = patch.object(type(get_ai()), "health_check", lambda self: health())
        patch_loop.start()
        patch_health.start()
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=15) as client:
            check("首页可访问", (await client.get("/")).status_code == 200)

            from wda import mail
            from wda.config import save_config

            async def mail_status():
                return (await client.get("/api/mail")).json()

            auth_code = "offline-mail-code-only"
            mail_response = await client.post("/api/mail/config", json={
                "provider": "qq", "user": "offline@qq.com", "password": auth_code,
            })
            configured = await mail_status()
            check("邮箱实际接口区分配置齐备与已验证", mail_response.status_code == 200
                  and configured["ready"] and not configured["last_test"]
                  and auth_code not in mail_response.text)
            revision = get_config().mail.connection_revision
            with patch.object(mail, "_imap_login", return_value=(None, "模拟登录被拒")):
                failed_mail = (await client.post("/api/mail/test", json={})).json()
            check("自测未通过如实返回并关联当前配置", failed_mail.get("ok") is False
                  and (await mail_status())["last_test"].get("imap") == "模拟登录被拒")
            verified_stub = {"at": "历史记录", "ok": True, "imap": "已登录", "smtp": "已登录"}
            mail._write_last_test(verified_stub, revision)
            await client.post("/api/mail/config", json={"provider": "qq", "user": "offline@qq.com"})
            check("相同配置保存不抹掉该配置的自测", (await mail_status())["last_test"].get("ok") is True)
            await client.post("/api/mail/config", json={"password": "a-different-offline-code"})
            mail._write_last_test(verified_stub, revision)
            check("更换授权码后旧自测不能通过迟到回执恢复", not (await mail_status())["last_test"])
            await asyncio.to_thread(save_config, {"mail": {"last_test": {**verified_stub, "connection_revision": revision}}})
            check("状态接口拒绝不属于当前配置的历史通过记录", not (await mail_status())["last_test"])
            github = (await client.get("/api/connectors")).json()
            gh = next((p for p in github.get("providers", []) if p.get("key") == "github"), {})
            check("真实本地连接器状态接口返回未绑定且不返回令牌", gh.get("connected") is False
                  and "access_token" not in gh and "token" not in gh)

            listed = await client.get("/api/workflows")
            check("列表接口", listed.status_code == 200 and listed.json().get("ok") is True,
                  listed.text[:120])
            check("列表是数组", isinstance(listed.json().get("items"), list))

            empty = await client.post("/api/workflows/save", json={"session_id": "local:nobody"})
            check("无派单时拒绝", empty.status_code == 400, empty.text[:120])
            check("拒绝有说明", "派单记录" in empty.text, empty.text[:160])

            payload = {
                "name": "接口自测流程", "goal": "验证工作流接口",
                "steps": [
                    {"no": 1, "title": "核对清单", "board": "info", "employee": "skill_specialist",
                     "goal": "读 notice.txt", "depends_on": [], "tools": ["read_text_file"],
                     "acceptance": ["回传资料编号"], "outputs": []},
                    {"no": 2, "title": "汇总缺口", "board": "data", "employee": "spreadsheet_specialist",
                     "goal": "汇总 orders.csv", "depends_on": [], "tools": ["data.csv_summary"],
                     "acceptance": ["总缺口 75"], "outputs": []},
                ],
                "verify": ["回传资料编号", "总缺口 75"],
            }
            saved = await client.post("/api/workflows/save", json=payload)
            check("保存接口", saved.status_code == 200 and saved.json().get("ok") is True,
                  saved.text[:160])
            workflow = (saved.json() or {}).get("workflow") or {}
            created_id = str(workflow.get("id") or "")
            check("返回 id", created_id.startswith("wf-"), created_id)
            check("步骤落库", len(workflow.get("steps") or []) == 2)

            after = (await client.get("/api/workflows")).json().get("items") or []
            check("列表里能看到", any(x.get("id") == created_id for x in after))
            uid = "browser-workflow-test"
            session = (await client.post("/api/sessions/create", json={"uid": uid})).json()["session"]
            request = {"id": created_id, "session_id": session["session_id"], "uid": uid}
            cases = [("pass", True, "returned"), ("missing", False, "returned"),
                     ("rework", True, "returned"), ("provider-error", False, "error"),
                     ("stop", False, "cancelled"), ("timeout", False, "timeout")]
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws?uid={uid}", origin=base) as ws:
                check("连接使用浏览器标识", json.loads(await ws.recv())["uid"] == uid)
                from wda.kernel import get_kernel
                from wda.plugins.subagent import BoardVerdict, SubTask

                plugin = get_kernel().get("subagent")
                plugin._remember_audit(
                    batch="natural-save-batch", brief="回读资料编号", parent_session_key=session["key"],
                    parent_operation_id="natural-test-source",
                    tasks=[SubTask(goal="读资料", board="info", started=1.0,
                                   parent_session_key=session["key"], tools=["read_text_file"],
                                   acceptance=["资料编号确实存在"])],
                    verdicts={"info": BoardVerdict("info", True)})
                save_turn = "chat-test-workflow-save"
                await ws.send(json.dumps({"id": save_turn, "session_id": session["session_id"],
                                          "text": "朋友，帮我把这个整理成一套完整可复现的工作流。"}, ensure_ascii=False))
                save_events = [event async for event in receive_round(ws, save_turn)]
                natural = (save_events[-1].get("meta") or {}).get("workflow") or {}
                check("聊天原句触发确定性保存并关联来源轮次",
                      save_events[-1]["type"] == "reply" and natural.get("source_turn") == "natural-test-source")
                natural_id = natural.get("id")
                if natural_id:
                    stored_natural = (await client.get("/api/workflows")).json()["items"]
                    check("自然语言保存的结果可从磁盘回读",
                          any(x.get("id") == natural_id and x.get("steps", [{}])[0].get("verified") is True
                              for x in stored_natural))
                    await client.post("/api/workflows/delete", json={"id": natural_id})
                else:
                    check("自然语言保存的结果可从磁盘回读", False)
                for mode, passed, outcome in cases:
                    turn = f"wf-test-{mode}"
                    run = await client.post("/api/workflows/run", json={**request, "turn_id": turn})
                    check(f"{mode} 提交返回相同轮次", run.status_code == 200 and run.json().get("turn_id") == turn, run.text[:160])
                    if run.status_code != 200:
                        break
                    if mode == "pass":
                        text = run.json()["text"]
                        check("重跑指令带两个步骤", "1. 核对清单" in text and "2. 汇总缺口" in text)
                        check("重跑指令带验收和重新授权约束", "总缺口 75" in text and "不是重放历史工具调用" in text)
                    events = []
                    async for message in receive_round(ws, turn):
                        events.append(message)
                        if mode == "stop" and len(events) == 1:
                            wrong = (await client.post("/api/abort", json={"turn_id": turn})).json()
                            check("错误发送者不取消该轮", wrong.get("ok") is False)
                            stop = (await client.post("/api/abort", json={"turn_id": turn, "uid": uid})).json()
                            check("按浏览器标识停止该轮", stop.get("ok") is True, str(stop))
                    final = events[-1]
                    check(f"{mode} 进度先于终态", events[0]["type"] == "progress")
                    meta = final.get("meta") or {}
                    check(f"{mode} 终态验收", meta.get("workflow_run") == {
                        "id": created_id, "passed": passed, "recorded": True, "outcome": outcome}, str(meta.get("workflow_run")))
                    execution = meta.get("execution") or {}
                    check(f"{mode} 回执轮次相同", execution.get("turn_id") == turn)
                    if mode == "pass":
                        check("回执含工具名和毫秒耗时", [(x["tool"], x["duration_ms"]) for x in execution["calls"]] == [("read_text_file", 17)])
                    if mode in ("stop", "timeout"):
                        status = "cancelled" if mode == "stop" else "unconfirmed"
                        check(f"{mode} 未完成的工具不报成功", execution.get("counts") == {status: 1})
                    listed_again = (await client.get("/api/workflows")).json()["items"]
                    row = next(x for x in listed_again if x["id"] == created_id)["runs"][-1]
                    check(f"{mode} 终态到达时已落盘", row["turn_id"] == turn and row["passed"] is passed and row["session"] == session["key"])

                from wda.trace import get_trace
                for mode, expected_kind, outcome, tool_status in (
                    ('pass', 'reply', 'returned', 'ok'),
                    ('provider-error', 'error', 'error', 'ok'),
                    ('stop', 'reply', 'cancelled', 'cancelled'),
                    ('timeout', 'error', 'timeout', 'unconfirmed'),
                ):
                    turn = f'chat-test-{mode}'
                    await ws.send(json.dumps({'id': turn, 'session_id': session['session_id'],
                                              'text': '请用板块派活工具实际调度数字员工。你是主管。'}, ensure_ascii=False))
                    async for message in receive_round(ws, turn):
                        if mode == 'stop' and message.get('kind') == 'tool_start':
                            stop = await client.post('/api/abort', json={'turn_id': turn, 'uid': uid})
                            check('普通对话可按发送者和轮次停止', stop.json().get('ok') is True)
                    snapshot = message.get('meta', {}).get('execution', {})
                    trace = [row for row in get_trace().read() if row.get('turn_id') == turn]
                    check(f'普通对话 {mode} 的终态类型和回执', message['type'] == expected_kind
                          and snapshot.get('turn_id') == turn and snapshot.get('counts') == {tool_status: 1}, str(message))
                    check(f'普通对话 {mode} 的磁盘终态先于回复', bool(trace)
                          and trace[-1]['kind'] == 'execution_turn_end' and trace[-1]['status'] == outcome
                          and trace[-1]['counts'] == snapshot.get('counts'), str(trace[-1:]))

            with patch.object(toolkit, 'run_tool_loop', real_tool_loop):
                await verify_live_workflow_settings(client, base, uid, session, gate=agent.gate, browser=browser)

            unknown = await client.post("/api/workflows/run", json={**request, "session_id": "missing-session"})
            check("未知会话不投递", unknown.status_code == 404)
            malformed = await client.post("/api/workflows/run", json={**request, "turn_id": "bad-turn"})
            check("非法轮次号不投递", malformed.status_code == 400)

            missing = await client.post("/api/workflows/run", json={"id": "wf-nope"})
            check("不存在的工作流报 404", missing.status_code == 404, missing.text[:100])

            gone = await client.post("/api/workflows/delete", json={"id": created_id})
            check("删除接口", gone.status_code == 200, gone.text[:100])
            created_id = ""
            rest = (await client.get("/api/workflows")).json().get("items") or []
            check("删完不在列表", all(x.get("id") != workflow.get("id") for x in rest))
    finally:
        if created_id:
            try:
                from wda.workflows import delete_workflow

                delete_workflow(created_id)
            except Exception:  # noqa: BLE001
                pass
        await agent.stop()
        server.cancel()
        await asyncio.gather(server, return_exceptions=True)

    print(f"共 {CHECKS} 项检查，失败 {len(FAILS)} 项")
    for line in FAILS:
        print("× " + line)
    print("== 结论：" + ("通过" if not FAILS else "不通过") + " ==")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description='工作流接口与执行约束自测')
    parser.add_argument('--browser', action='store_true', help='加跑无头 Edge 到真实本地服务的操作闭环')
    raise SystemExit(asyncio.run(main(browser=parser.parse_args().browser)))
