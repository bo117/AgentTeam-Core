#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""使用真正无头 Edge 对生产页面的临时副本做 DOM/UI 验收。"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = ROOT / "wda" / "web" / "index.html"
OUTPUTS = ROOT / "outputs"
SCREENSHOTS = {
    'chat': OUTPUTS / '新版主对话.png',
    'thread': OUTPUTS / '新版对话进行中.png',
    'forum': OUTPUTS / '新版聊天室.png',
    'narrow': OUTPUTS / '新版窄窗口.png',
    'workflows': OUTPUTS / '新版工作流.png',
    'workflow-settings': OUTPUTS / '工作流设置.png',
    'connectors': OUTPUTS / '新版连接器.png',
    'provider': OUTPUTS / '模型供应商切换.png',
}
RESULT_JSON = OUTPUTS / '新版界面验收结果.json'


class OutputParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_output = False
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if dict(attrs).get("id") == "test-output":
            self.in_output = True

    def handle_endtag(self, tag):
        if tag == "pre" and self.in_output:
            self.in_output = False

    def handle_data(self, data):
        if self.in_output:
            self.parts.append(data)


def find_edge() -> str:
    candidates = [
        os.environ.get("PROGRAMFILES(X86)", "") + "/Microsoft/Edge/Application/msedge.exe",
        os.environ.get("PROGRAMFILES", "") + "/Microsoft/Edge/Application/msedge.exe",
        os.environ.get("LOCALAPPDATA", "") + "/Microsoft/Edge/Application/msedge.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    raise FileNotFoundError("未找到 Microsoft Edge msedge.exe")


def make_probe(source: str, path: Path) -> None:
    prelude = r"""
<script>
(() => {
  const state = {
    ai: {provider: 'stub', model: 'headless-test-model'},
    stats: {version: 'test'},
    context: {percent: 17, messages: 3, window: 1000, session_total: 42, compactions: 0},
    spaces: {count: 1, files: [], items: [{title: '验收空间', active: true, files: 0}]},
    tasks: {open: [], done: []}, schedules: {count: 0, items: []},
    profile: {count: 0, entries: []}, skills: {count: 0, items: []},
    wechat: {connected: false, headline: '无头验收桩，不连接微信'}, catalog: {count: 0},
    control: {active: false}
  };
  const settings = {ai: {provider: 'stub', model: 'headless-test-model', has_key: false},
    providers: [{id: 'stub', label: '测试供应商'}], web: {port: 8848}, adapters: {}};
  const sent = [], forumCalls = [];
  let forumRoom = null;
  let mailbox = {ready:false, last_test:{}, provider:'qq', provider_label:'QQ 邮箱',
    user_masked:'t***@qq.com', providers:[{id:'qq', label:'QQ 邮箱', how:'用授权码'}]};
  const connectorCalls = [];
  window.__connectorCalls = connectorCalls;
  window.__mailTestOk = false;
  window.__popupCount = 0;
  window.__abortRequests = [];
  window.open = () => { window.__popupCount++; };
  const response = (data, status = 200) => ({ok: status < 400, status, json: async () => data});
  class FakeWebSocket {
    constructor(url) {
      this.url = url; this.sent = sent; this.readyState = 0;
      window.__fakeWs = this;
      setTimeout(() => { this.readyState = 1; if (this.onopen) this.onopen(); }, 0);
    }
    send(value) { sent.push(JSON.parse(value)); }
    close() { this.readyState = 3; if (this.onclose) this.onclose(); }
    emit(message) {
      const correlated = {...message};
      if (!correlated.reply_to && sent.length && ['reply', 'error', 'ack'].includes(correlated.type)) {
        correlated.reply_to = sent.at(-1).id;
        if (correlated.type !== 'ack' && this.lastReply === correlated.reply_to) delete correlated.reply_to;
        else if (correlated.type !== 'ack') this.lastReply = correlated.reply_to;
      }
      if (this.onmessage) this.onmessage({data: JSON.stringify(correlated)});
    }
  }
  window.startServerAuth = start => { void start(); };
  window.WebSocket = FakeWebSocket;
  window.__uiTest = {state, settings, sent, forumCalls, rejectNextForumStart: false,
    wfCalls: [],
    wfSample: {id: 'wf-test01', name: '订单缺口排查', goal: '核对缺口并出简报',
      steps: [
        {no: 1, title: '信息核验', board: 'info', employee: 'skill_specialist', depends_on: [],
         tools: ['read_text_file'], acceptance: ['回传资料编号'], outputs: []},
        {no: 2, title: '汇总缺口', board: 'data', employee: 'spreadsheet_specialist',
         depends_on: ['info'], tools: ['data.csv_summary'], acceptance: ['总缺口 75'], outputs: []},
      ], verify: ['回传资料编号', '总缺口 75'], notes: '来自一次真实协作的执行记录'},
    finishForum(status, winner = '按议题、决定、待办三栏归档。', summary = '推荐按“议题、决定、待办”三栏归档。每项待办注明负责人和期限。') {
      Object.assign(forumRoom, {alive: false, status, summary: status === 'decided' ? summary : '讨论已结束。', verdict: status === 'decided'
        ? {decided: true, winner_text: winner} : {decided: false}});
  }};
  window.prompt = () => 'v000123';
  window.fetch = async (url, options = {}) => {
    const u = String(url);
    if (u === '/api/connectors') {
      connectorCalls.push(u);
      return response({providers:[{key:'github', name:'GitHub', kind:'device', connected:false, has_client_id:true}]});
    }
    if (u === '/api/connectors/start') {
      connectorCalls.push(u);
      return response({ok:true, user_code:'ABCD-EFGH', verification_uri:'https://github.com/login/device', interval:2});
    }
    if (u === '/api/connectors/poll') { connectorCalls.push(u); return response({state:'waiting'}); }
    if (u === '/api/mcp/presets') { connectorCalls.push(u); return response({presets:[]}); }
    if (u === '/api/mail') { connectorCalls.push(u); return response({...mailbox}); }
    if (u === '/api/mail/config') {
      connectorCalls.push(u);
      mailbox = {...mailbox, ready:true, last_test:{}, has_password:true};
      return response({ok:true});
    }
    if (u === '/api/mail/test') {
      connectorCalls.push(u);
      const last_test = {ok:window.__mailTestOk, at:'本轮', imap:'已登录', smtp:window.__mailTestOk ? '已登录，未发信' : '登录被拒'};
      mailbox = {...mailbox, last_test};
      return response(last_test);
    }
    if (u.startsWith('/api/forum/start?')) {
      const body = JSON.parse(options.body); forumCalls.push(['start', body]);
      if (window.__uiTest.rejectNextForumStart) {
        window.__uiTest.rejectNextForumStart = false;
        return response({ok: false, detail: '测试：讨论服务暂不可用。'}, 503);
      }
      forumRoom = {id: 'f-abcdef', topic: body.topic, status: 'running', alive: true,
        speaker_no: 2, max_rounds: 2, rounds: [{no: 1, phase: 'review', options: ['A', 'B']}], notes: []};
      return response({ok: true, room_id: forumRoom.id}, 201);
    }
    if (u.startsWith('/api/forum/stop?')) {
      forumCalls.push(['stop', JSON.parse(options.body)]);
      Object.assign(forumRoom, {alive: false, status: 'cancelled', summary: '已停止，保留讨论记录。'});
      return response({ok: true});
    }
    if (u.startsWith('/api/forum/note?')) {
      const body = JSON.parse(options.body); forumCalls.push(['note', body]);
      forumRoom.notes.push({note: body.note});
      Object.assign(forumRoom, {alive: true, status: 'running'});
      return response({ok: true});
    }
    if (u.startsWith('/api/forum/detail?')) return response({ok: true, room: forumRoom});
    if (u.startsWith('/api/forum?')) return response({ok: true, mounted: true, rooms: forumRoom ? [forumRoom] : []});
    if (u.startsWith('/api/workflows/save')) {
      const body = JSON.parse(options.body || '{}');
      window.__uiTest.wfCalls.push(['save', body]);
      return response({ok: true, workflow: window.__uiTest.wfSample});
    }
    if (u.startsWith('/api/workflows/run')) {
      const body = JSON.parse(options.body || '{}');
      window.__uiTest.wfCalls.push(['run', body]);
      const result = {ok: true, turn_id: body.turn_id,
        text: '按工作流「订单缺口排查」重跑一次。\n1. 信息核验\n2. 汇总缺口',
        workflow: window.__uiTest.wfSample};
      if (window.__uiTest.fastWorkflow) window.__fakeWs.emit({type: 'reply', reply_to: body.turn_id,
        text: '快速重跑结果', meta: {workflow_run: {passed: true, recorded: true, outcome: 'returned'}}});
      return response(result);
    }
    if (u.startsWith('/api/workflows/settings?')) return response({ok:true, workflow:window.__uiTest.wfSample,
      skills:[{id:'review-style', title:'交付校对'}], tools:['read_text_file', 'data.csv_summary']});
    if (u === '/api/workflows/update') {
      const body = JSON.parse(options.body || '{}');
      window.__uiTest.wfCalls.push(['update', body]);
      if (body.name === '拒绝测试') return response({ok:false, detail:'设置测试拒绝'}, 400);
      const {uid, ...changes} = body;
      Object.assign(window.__uiTest.wfSample, changes);
      return response({ok:true, workflow:window.__uiTest.wfSample});
    }
    if (u.startsWith('/api/workflows/delete')) {
      window.__uiTest.wfCalls.push(['delete', JSON.parse(options.body || '{}')]);
      return response({ok: true});
    }
    if (u.startsWith('/api/workflows')) return response({ok: true, items: [window.__uiTest.wfSample]});
    if (u === '/api/sessions/create') return response({ok: true, session: {session_id: 'session-workflow-test'}});
    if (u.startsWith('/api/sessions/detail')) return response({ok: true, history: [], session: {session_id: 'session-workflow-test', status: 'active'}});
    if (u.startsWith('/api/sessions?')) return response({items: [], active: ''});
    if (u.startsWith('/api/state')) return response(state);
    if (u === '/api/settings' && options.method === 'POST') {
      (window.__settingsWrites ||= []).push(JSON.parse(options.body));
      return response({ok: true});
    }
    if (u === '/api/settings') return {json: async () => settings};
    if (u === '/api/catalog') return {json: async () => ({ok: true, summary: '测试能力', groups: []})};
    if (u === '/api/abort') {
      window.__abortRequests.push(JSON.parse(options.body || '{}'));
      return response({ok:true, note:'验收桩已收到停止请求'});
    }
    return {json: async () => ({ok: true})};
  };
  window.addEventListener('error', e => { if (!window.__probeError) window.__probeError = String(e.message || e.error || e); });
  window.addEventListener('unhandledrejection', e => { if (!window.__probeError) window.__probeError = String(e.reason?.stack || e.reason || e); });
  setTimeout(() => {
    if (!document.getElementById('test-output')?.textContent) {
      const out = document.getElementById('test-output') || document.body.appendChild(document.createElement('pre'));
      out.id = 'test-output'; out.hidden = true;
      out.textContent = JSON.stringify({pass: false, transport: 'FakeWebSocket + fetch stub；不是实机 server', scope: '生产页面真实 DOM；使用模拟后端', checks: [], errors: [window.__probeError || '探针超时或页面脚本异常']});
    }
  }, 8000);
})();
</script>
"""
    harness = r"""
<script>
(async () => {
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const checks = [];
  const check = (name, pass, detail = '') => checks.push({name, pass: !!pass, detail});
  const q = s => document.querySelector(s);
  const qa = s => [...document.querySelectorAll(s)];
  const ws = () => window.__fakeWs;
  for (let i = 0; !ws() && i < 50; i++) await sleep(50);
  if (!ws()) throw new Error(window.__probeError || '应用未创建 WebSocket');
  await sleep(30);
  const shot = location.hash.match(/^#shot-(chat|forum|thread|narrow|workflows|workflow-settings|connectors|provider)$/)?.[1];
  if (shot) {
    if (shot === 'provider') {
      const settings = window.__uiTest.settings;
      settings.ai = {provider:'deepseek', model:'deepseek-v4-pro', has_key:true, reasoning_effort:'high'};
      settings.providers = [
        {id:'deepseek', label:'DeepSeek 官方', models:[{id:'deepseek-v4-pro', reasoning_levels:['low','high','max']}]},
        {id:'openai', label:'OpenAI'}, {id:'anthropic', label:'Anthropic'},
        {id:'moonshot', label:'月之暗面 Kimi'}, {id:'zhipu', label:'智谱 GLM'},
        {id:'dashscope', label:'阿里百炼 DashScope'}, {id:'hunyuan', label:'腾讯混元'},
        {id:'minimax', label:'MiniMax'}, {id:'volcengine', label:'火山方舟'},
      ];
      q('#chip-model')?.click();
      await sleep(150);
    }
    if (shot === 'connectors') {
      q('#nav-primary button[data-view=mcp]')?.click();
      await sleep(600);
    }
    if (shot === 'workflows' || shot === 'workflow-settings') {
      q('#nav-primary button[data-view=workflows]')?.click();
      await sleep(600);
      if (shot === 'workflow-settings') {
        Object.assign(window.__uiTest.wfSample, {name:'供应链缺口核验',
          company:{name:'示例企业', context:'仅统计已确认订单，按仓库分别核算发货缺口。'},
          default_skills:['review-style'], permissions:{mode:'restrict', tools:['read_text_file']}});
        [...qa('#pv-body .wf-actions button')].find(b => b.textContent === '工作流设置')?.click();
        await sleep(150);
        q('#pv-body .wf-settings')?.scrollIntoView({block:'center'});
      }
    }
    if (shot === 'thread') {
      q('#input').value = '帮我查一下哪些订单还没发完，先处理缺口最大的仓库。';
      q('#send').click();
      ws().emit({type:'operation', meta:{operation:{step:'已核对出货记录，正在按仓汇总'}}});
      ws().emit({type:'reply', text:'B 库优先处理。\n\n这批订单共 400 件，已发 325 件，还差 75 件。\n\n- A 库：缺 30 件\n- B 库：缺 45 件\n\n建议先确认 B 库的包装恢复时间，再安排补发。'});
    }
    if (shot === 'forum' || shot === 'narrow') {
      q('.sb-panelrow[data-view=forum]')?.click();
      await sleep(80);
      q('#forum-quick-input').value = '怎样调整门店故障工单的分流流程？';
      q('#forum-quick-form').requestSubmit();
      await sleep(80);
      window.__uiTest.finishForum('decided', '收银离线归门店运营，支付链路异常交给 IT。',
        '按故障影响分流：可继续收银的门店先启用本地兜底；支付链路由 IT 恢复，验证通过后再关闭工单。');
      await sleep(5500);
    }
    return;
  }

  const visible = node => !!node && node.getClientRects().length > 0 && getComputedStyle(node).visibility !== 'hidden';
  const rect = node => node?.getBoundingClientRect();
  const inside = node => {
    const r = rect(node);
    return visible(node) && r.left >= -1 && r.top >= -1 && r.right <= innerWidth + 1 && r.bottom <= innerHeight + 1;
  };
  const narrow = innerWidth <= 790;
  const hero = q('.workspace-start');
  check('首页顶部导航固定，欢迎语和输入框相邻', inside(hero) && inside(q('#input')) && rect(q('#topbar')).top === 0
    && rect(q('.ib-card')).top - rect(hero).bottom < 40, `${innerWidth}×${innerHeight}; welcome=${Math.round(rect(hero)?.top || 0)}, input=${Math.round(rect(q('#input'))?.top || 0)}`);
  check('主对话只显示一个输入框与一个模型入口', qa('textarea').filter(visible).length === 1 && inside(q('#chip-model')) && !visible(q('#workspace-model')));
  check('常用导航直达（含工作流和连接器），次要工具默认折叠', qa('#nav-primary button').length === 6
    && qa('#nav-primary button').every(inside)
    && qa('#nav-primary button').some(b => (b.textContent || '').includes('工作流'))
    && !q('.sb-workspaces').open && !visible(q('#nav button')));
  check('连接状态来自当前传输', q('#workspace-link').dataset.state === 'online');
  const pickerTrigger = q('#chip-model');
  const testSettings = window.__uiTest.settings;
  const initialProviders = testSettings.providers;
  const initialAI = testSettings.ai;
  testSettings.providers = [
    {id:'deepseek', label:'DeepSeek 官方', models:[{id:'deepseek-test',reasoning_levels:['low','high','max']}]},
    {id:'openai', label:'OpenAI', models:[{id:'gpt-test',label:'GPT 测试'}]},
    {id:'custom', label:'自定义供应商', models:[]},
  ];
  testSettings.ai = {provider:'deepseek', model:'deepseek-test', has_key:true, reasoning_effort:'high'};
  pickerTrigger.focus();
  pickerTrigger.click();
  await sleep(80);
  const picker = q('#workspace-provider-dialog');
  const bounds = rect(picker);
  check('模型供应商弹窗始终居中且在窗口内', inside(picker) && picker.matches(':modal')
    && Math.abs(bounds.left - (innerWidth - bounds.right)) < 2
    && Math.abs(bounds.top - (innerHeight - bounds.bottom)) < 2,
    bounds ? `${bounds.left},${bounds.top},${bounds.width},${bounds.height}` : '未找到弹窗');
  const chooser = picker?.querySelector('select[name=model]');
  const keyField = picker?.querySelector('input[name=secret]');
  check('每个供应商有小标识，当前项选中且模型正确', picker?.querySelectorAll('.wp-provider-mark').length === 3
    && picker.querySelector('input[name=provider]:checked')?.value === 'deepseek' && chooser?.value === 'deepseek-test');
  check('支持推理时回显 High 并可保存 Max', picker?.querySelector('[data-level="high"]')?.getAttribute('aria-pressed') === 'true'
    && !!picker.querySelector('[data-level="max"]'));
  picker?.querySelector('[data-level="max"]')?.click();
  picker?.querySelector('button[type=submit]')?.click();
  await sleep(80);
  check('Max 原样写入模型配置', window.__settingsWrites?.at(-1)?.ai?.reasoning_effort === 'max');
  pickerTrigger.click();
  await sleep(80);
  const reopened = q('#workspace-provider-dialog');
  const switchedKey = reopened?.querySelector('input[name=secret]');
  const switchedModel = reopened?.querySelector('select[name=model]');
  if (switchedKey) switchedKey.value = 'not-for-openai';
  reopened?.querySelector('input[value=openai]')?.closest('label')?.click();
  check('选择其他供应商时更新模型并清空上一家的密钥', switchedModel?.options[1]?.value === 'gpt-test' && switchedKey?.value === '');
  check('未声明能力的模型不显示 Max', !reopened?.querySelector('[data-level="max"]'));
  if (switchedModel) switchedModel.value = 'gpt-test';
  reopened?.querySelector('button[type=submit]')?.click();
  await sleep(80);
  const write = window.__settingsWrites?.at(-1)?.ai;
  check('保存发送所选供应商及模型，关闭后焦点还原', write?.provider === 'openai' && write?.model === 'gpt-test'
    && !('api_key' in write) && !q('#workspace-provider-dialog') && document.activeElement === pickerTrigger);
  testSettings.provider_locked = true;
  pickerTrigger.click();
  await sleep(80);
  check('环境变量锁定供应商时不可切换', qa('#workspace-provider-dialog input[name=provider]').length === 3
    && qa('#workspace-provider-dialog input[name=provider]').every(input => input.disabled));
  q('#workspace-provider-dialog .wp-close')?.click();
  await sleep(30);
  check('右上角关闭按钮可直接退出弹窗', !q('#workspace-provider-dialog'));
  delete testSettings.provider_locked;
  testSettings.providers = initialProviders;
  testSettings.ai = initialAI;
  const ex = q('.workspace-example'), exInput = q('#input');
  ex?.click();
  check('示例只填草稿，不发送', exInput.value === ex?.dataset.example && window.__uiTest.sent.length === 0 && document.activeElement === exInput);
  exInput.value = '已有的草稿'; ex?.click();
  check('点击示例不覆盖已有草稿', exInput.value === '已有的草稿');
  exInput.value = ''; exInput.dispatchEvent(new Event('input', {bubbles:true}));
  const expectedSide = !narrow;
  check('默认侧栏符合窗口尺寸', q('#btn-side').getAttribute('aria-expanded') === String(expectedSide));
  if (narrow) {
    const beforeWidth = rect(q('.centerCol')).width;
    q('#btn-side').click();
    check('窄窗口可展开工具，主区不被挤压', rect(q('.centerCol')).width === beforeWidth && q('#btn-side').getAttribute('aria-expanded') === 'true');
    q('.sb-workspaces summary').click();
    check('窄窗口的更多工具仍可打开', inside(q('#nav [data-view=code]')));
    q('.sb-workspaces summary').click(); q('#btn-side').click();
  }

  check('使用 FakeWebSocket 捕获实例', !!ws(), ws() ? ws().url : '未捕获实例');
  check('测试 transport 非实机 server', window.__uiTest.sent.length === 0,
    '所有发送仅进入 FakeWebSocket.sent');

  // operation 事件已经与 thinking/tool 事件统一归档到同一条 .steps，
  // 不再维护旧的 operation-card / reply_to 分栏。这里按真实单轮消息验证：
  // 两条过程都能进入同一个过程栏，最终回复紧跟着这一轮出现。
  ws().emit({type: 'operation', meta: {operation: {step: 'A-步骤-1'}}});
  ws().emit({type: 'operation', meta: {operation: {step: 'A-步骤-2'}}});
  ws().emit({type: 'reply', text: 'A-最终结果'});
  await sleep(30);
  const processEntry = qa('.entry.bot').find(c => c.textContent.includes('A-最终结果'));
  const processBox = processEntry && processEntry.querySelector('.steps');
  const processNotes = processBox ? [...processBox.querySelectorAll('.step-note')] : [];
  check('operation 事件归档到统一 steps', !!processBox && processNotes.length === 2,
    `过程栏=${!!processBox}，过程条数=${processNotes.length}`);
  check('多条 step 同时可见', processNotes.some(n => n.textContent.includes('A-步骤-1'))
    && processNotes.some(n => n.textContent.includes('A-步骤-2')), '两条过程都应可见');
  check('最终结果与本轮过程同卡，正文在折叠过程前', !!processEntry && processEntry.textContent.includes('A-最终结果')
    && !!processBox && processBox.closest('details')?.open === false
    && processEntry.querySelector('.body').firstElementChild !== processBox.closest('details'));
  ws().emit({type:'reply', text:'主管结论：A 库优先。', files:[{name:'缺口.csv', url:'/file/fixture.csv', size:6}],
    meta:{execution:{elapsed_ms:74, calls:[
      {call_no:1, board:'info', employee_id:'核验岗', tool:'read_text_file', duration_ms:0, status:'ok', start_offset_ms:8},
      {call_no:2, board:'data', employee_id:'汇总岗', tool:'data.csv_summary', duration_ms:35, status:'ok', start_offset_ms:27},
    ], checks:[{board:'info', attempt:0, passed:true}]}}});
  await sleep(20);
  const proof = qa('.entry.bot').at(-1);
  const receipt = proof?.querySelector('.execution-receipt');
  const artifact = proof?.querySelector('.files');
  check('结论和产物在前、展开回执可逐岗和逐次核对', !!receipt && !receipt.open && !!artifact
    && !!(artifact.compareDocumentPosition(receipt) & Node.DOCUMENT_POSITION_FOLLOWING)
    && proof.querySelector('.body').firstElementChild.textContent.includes('主管结论')
    && receipt.querySelectorAll('.receipt-role').length === 2 && receipt.textContent.includes('0 毫秒')
    && receipt.querySelector('.receipt-reviews li').textContent.includes('第 1 次 · 通过'));

  const pair = (kind, task_id, more = {}) => ({kind, id: 'same-call-id', task_id, ...more});
  const starts = [pair('tool_start', 'a', {label: '读取资料', board: 'info'}),
                  pair('tool_start', 'b', {label: '汇总订单', board: 'data'})];
  const finishes = [pair('tool_end', 'a', {ok: true, summary: '读取完成', ms: 0}),
                    pair('tool_end', 'other', {ok: true, summary: '错误归属', ms: 99})];
  const probe = window.__stepProbe;
  const sameIds = probe.mergeSteps([...starts, ...finishes]);
  check('归档按任务与工具调用 ID 配对，不串岗', sameIds.length === 2 && sameIds[0].ok === true
    && sameIds[0].ms === 0 && sameIds[1].ok == null);
  probe.showPending();
  for (const event of [...starts, ...finishes]) probe.applyProgressDom(event);
  const liveRows = qa('#pending-steps .step-run');
  check('实时同 ID 并行工具不串岗，零毫秒可见', liveRows.length === 2
    && liveRows[0].textContent.includes('info · 读取资料') && liveRows[0].classList.contains('ok')
    && liveRows[0].querySelector('.s-ms')?.textContent.includes('0 毫秒') && liveRows[1].classList.contains('running'));
  probe.clearPending();

  // 队列时序按真实 send/onmessage 链路验收：第二条只能在第一条最终回复后发出，
  // ack 只是回执，不能提前 flush；不能只检查 queue-hint 的文案。
  const input = q('#input');
  const sendButton = q('#send');
  const queueStart = window.__uiTest.sent.length;
  if (input && sendButton) {
    input.value = '中文输入法正在选词';
    input.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', isComposing: true, bubbles: true}));
    check('中文输入法选词不发送', window.__uiTest.sent.length === queueStart && input.value.includes('选词'));
    input.value = '队列第一条';
    sendButton.click();
    await sleep(20);
    const stop = q('#btn-abort');
    check('运行中停止按钮可见且指向当前轮次', visible(stop) && stop.getAttribute('aria-label') === '停止本轮');
    stop?.click();
    await sleep(20);
    check('停止仅发送本轮编号和当前连接标识', window.__abortRequests.length === 1
      && window.__abortRequests[0].turn_id === window.__uiTest.sent.at(-1).id
      && window.__abortRequests[0].uid === new URL(ws().url).searchParams.get('uid'));
    input.value = '队列第二条';
    sendButton.click();
    input.value = '队列第三条';
    sendButton.click();
    input.value = '另外一条尚未发送的草稿';
    await sleep(30);
    check('两条待发送消息均入队', window.__uiTest.sent.length === queueStart + 1
      && q('#queue-hint')?.textContent.includes('2 条待发送'), q('#queue-hint')?.textContent || '');
    ws().emit({type: 'reply', reply_to: 'unrelated-window', text: '无关消息'});
    check('其他轮次回复不会释放待发消息', window.__uiTest.sent.length === queueStart + 1);
    ws().emit({type: 'ack', text: '收到，处理中…'});
    await sleep(30);
    check('ack 不会提前发送排队消息', window.__uiTest.sent.length === queueStart + 1,
      JSON.stringify(window.__uiTest.sent));
    ws().emit({type: 'reply', text: '队列第一条完成'});
    await sleep(220);
    const queuedSent = window.__uiTest.sent.slice(queueStart).map(x => x.text);
    check('最终回复后按顺序发送排队消息', queuedSent[0] === '队列第一条'
      && queuedSent[1] === '队列第二条', queuedSent.join(' || '));
    ws().emit({type: 'reply', text: '队列第二条完成'});
    check('第三条不被覆盖，草稿不被自动发送清空',
      window.__uiTest.sent.at(-1).text === '队列第三条' && input.value.includes('草稿'));
    ws().emit({type: 'reply', text: '队列第三条完成'});
    input.value = '';
    await sleep(20);
  } else {
    check('队列消息真实交互入口存在', false, '缺少 #input 或 #send');
  }

  const xss = '<img src=x onerror=alert(1)> <scr' + 'ipt>window.__xss=1</scr' + 'ipt>';
  ws().emit({type: 'reply', text: xss});
  await sleep(20);
  const latest = qa('.entry.bot').at(-1);
  check('XSS 输入仅作为文本', !!latest && latest.querySelector('img') === null
    && latest.querySelector('script') === null && latest.textContent.includes(xss),
    '不应创建 img/script 节点');

  ws().emit({type: 'reply', text: '结构化确认消息', meta: {
    coding_confirmation: {action: '写入测试文件', confirmation_id: 'confirm-xyz'}
  }});
  await sleep(20);
  const confirm = q('.confirm-box button');
  check('结构化 coding_confirmation 渲染确认按钮', !!confirm && confirm.textContent === '确认执行');
  if (confirm) confirm.click();
  await sleep(20);
  check("点击确认发送'确认执行 <id>'", window.__uiTest.sent.some(x => x.text === '确认执行 confirm-xyz'),
    JSON.stringify(window.__uiTest.sent));
  // 确认本身是一次真实发送，会建立 pending 状态；补一条最终回执，
  // 再验证代码面板按钮，避免把「排队机制」误判成「按钮没发命令」。
  ws().emit({type: 'reply', text: '确认操作已完成'});
  await sleep(20);

  const openCode = async () => {
    if (narrow && q('#btn-side').getAttribute('aria-expanded') === 'false') q('#btn-side').click();
    q('.sb-workspaces').open = true;
    q('.sb-panelrow[data-view=code]')?.click();
    await sleep(40);
  };
  await openCode();
  check('侧栏能打开代码版本页面', q('#v-page.on #pv-body .code-actions') !== null);
  const labels = qa('#pv-body button').map(b => b.textContent.trim());
  check('历史/diff/restore/撤销按钮存在', ['历史记录', '查看 diff', '恢复版本', '撤销一次修改'].every(x => labels.includes(x)), labels.join('|'));

  const prefix = '"D:/Agent/wechat-desktop-agent" ';
  const byText = text => qa('#pv-body button').find(b => b.textContent.trim() === text);
  const clickAndReply = async (label, replyText) => {
    await openCode();
    const currentPath = q('#pv-body input[type=text]');
    if (currentPath) currentPath.value = 'D:/Agent/wechat-desktop-agent';
    byText(label)?.click();
    await sleep(20);
    ws().emit({type: 'reply', text: replyText});
    await sleep(20);
  };
  await clickAndReply('历史记录', '历史记录结果');
  await clickAndReply('查看 diff', 'diff 结果');
  await clickAndReply('恢复版本', '恢复结果');
  await clickAndReply('撤销一次修改', '撤销结果');
  const sentText = window.__uiTest.sent.map(x => x.text);
  check('发送命令真实对应', sentText.includes(prefix + '代码历史') && sentText.includes(prefix + '代码 diff')
    && sentText.includes(prefix + '代码恢复 v000123') && sentText.includes(prefix + '代码撤销 v000123'), sentText.join(' || '));

  window.__uiTest.state.control = {active: true, label: '测试操作消息（仅界面验收）'};
  ws().onopen();
  await sleep(50);
  check('busy label 更新可测 DOM', q('#control.on .what')?.textContent.includes('测试操作消息（仅界面验收）'),
    q('#control .what')?.textContent || '无 busy label');

  const chatBox = q('#input').getBoundingClientRect();
  check('主对话框可见并位于视口内', chatBox.width > 200 && chatBox.bottom <= innerHeight);
  q('.sb-panelrow[data-view=forum]')?.click();
  await sleep(60);
  let quick = q('#forum-quick-input');
  check('聊天室不再套用管理页面的标题和筛选栏', !!q('#v-page.forum-view #pv-body') && !q('#v-page .mk-hero') && !q('#pv-nav'));
  check('聊天室只有一个主要输入框且发送按钮未裁切', !!quick && qa('#v-page.on textarea').length === 1 && inside(quick) && inside(q('#forum-quick-send')), `${innerWidth}×${innerHeight}; form bottom=${Math.round(rect(q('#forum-quick-form'))?.bottom || 0)}`);
  if (quick) {
    quick.value = '未提交的讨论草稿';
    quick.dispatchEvent(new Event('input', {bubbles:true}));
    q('#nav-primary [data-view=chat]')?.click();
    q('#nav-primary [data-view=forum]')?.click();
    await sleep(60);
    quick = q('#forum-quick-input');
    check('切换回聊天室保留议题草稿', quick?.value === '未提交的讨论草稿' && window.__uiTest.forumCalls.length === 0);
    const openSettings = q('#forum-new-room');
    openSettings.focus(); openSettings.click();
    const dialog = q('dialog#forum-composer');
    const formTopic = q('#fm-topic');
    const start = q('.forum-form-footer .btn');
    check('讨论设置在视口内，带入草稿并聚焦议题', dialog?.open && inside(q('.forum-composer-card'))
      && inside(formTopic) && document.activeElement === formTopic && formTopic.value === quick.value);
    if (dialog && formTopic && start) {
      formTopic.value = '太短'; start.click();
      const fieldError = q('#forum-form-error');
      check('无效议题在弹层内报错且不发送', visible(fieldError) && fieldError.textContent.includes('至少需要四个字')
        && window.__uiTest.forumCalls.length === 0 && document.activeElement === formTopic,
        `提示=${fieldError?.textContent}，请求=${window.__uiTest.forumCalls.length}，焦点=${document.activeElement?.id}`);
      formTopic.value = '如何整理会议记录';
      q('#fm-cons').value = '限制为三栏';
      window.__uiTest.rejectNextForumStart = true;
      start.click();
      await sleep(40);
      const calls = window.__uiTest.forumCalls;
      check('创建失败保留表单、显示错误并恢复提交按钮', dialog.open && q('#forum-form-error').textContent.includes('讨论服务暂不可用')
        && !start.disabled && formTopic.value === '如何整理会议记录' && calls[0]?.[1]?.constraints === '限制为三栏');
      dialog.dispatchEvent(new Event('cancel', {cancelable:true}));
      check('关闭设置保留原草稿并恢复入口焦点', !q('#forum-composer') && quick.value === '未提交的讨论草稿'
        && document.activeElement === openSettings);
    }
    const callIndex = window.__uiTest.forumCalls.length;
    quick.value = '如何整理会议记录';
    quick.dispatchEvent(new Event('input', {bubbles:true}));
    q('#forum-quick-form').requestSubmit();
    await sleep(60);
    const startCall = window.__uiTest.forumCalls[callIndex];
    check('单输入框创建房间', startCall?.[0] === 'start' && startCall[1].topic === '如何整理会议记录'
      && q('.forum-message')?.textContent === '如何整理会议记录' && quick.value === '');
    if (narrow) {
      const history = q('#forum-history-toggle');
      check('窄窗口默认不占用空间显示讨论记录', inside(history) && !visible(q('#forum-history')));
      history.click();
      check('窄窗口可展开历史并将焦点移入当前讨论', history.getAttribute('aria-expanded') === 'true'
        && inside(q('.forum-room')) && document.activeElement === q('.forum-room'));
      document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}));
      check('窄窗口按退出键收起历史并恢复焦点', history.getAttribute('aria-expanded') === 'false'
        && !visible(q('#forum-history')) && document.activeElement === history);
      history.click();
      q('.forum-room').click();
      await sleep(60);
      check('选中讨论后自动收起历史，焦点回到输入框', !visible(q('#forum-history')) && document.activeElement === quick);
    }
    qa('#forum-detail button').find(b => b.textContent === '停止讨论')?.click();
    await sleep(50);
    check('停止后显示结论和可折叠过程', q('.forum-final')?.textContent.includes('已停止')
      && !!q('.forum-round-detail:not([open])') && !q('#forum-quick-send')?.disabled);
    const draftButton = () => qa('.forum-final button').find(b => b.textContent === '带到对话起草任务');
    check('停止的讨论不提供推荐方案交接', !draftButton());
    quick.value = '限制为三个步骤';
    q('#forum-quick-form').requestSubmit();
    await sleep(60);
    check('同一个输入框补充约束重投', window.__uiTest.forumCalls.at(-1)?.[0] === 'note'
      && window.__uiTest.forumCalls.at(-1)[1].note === '限制为三个步骤');
    window.__uiTest.finishForum('tie');
    q('.sb-panelrow[data-view=forum]')?.click();
    await sleep(80);
    check('平局没有推荐方案交接入口', !!q('.forum-final') && !draftButton());
    window.__uiTest.finishForum('decided');
    q('.sb-panelrow[data-view=forum]')?.click();
    await sleep(80);
    const before = window.__uiTest.sent.length;
    check('讨论结论的交接按钮在结论卡范围内', inside(draftButton()) && rect(draftButton()).left - rect(q('.forum-final')).left >= 12);
    q('#input').value = '保留现有草稿';
    draftButton()?.click();
    check('已有草稿时交接不改写且不发送', !!draftButton() && q('#input').value === '保留现有草稿'
      && window.__uiTest.sent.length === before);
    q('#input').value = '';
    draftButton()?.click();
    check('推荐方案只进入正常对话草稿，不执行也不发送', !!q('#v-chat.on')
      && q('#input').value.includes('如何整理会议记录') && q('#input').value.includes('按议题、决定、待办三栏归档。')
      && q('#input').value.includes('不要执行') && window.__uiTest.sent.length === before);
  }

  // ---- 工作流：入口可见 → 面板 → 右键存成工作流 → 按这个跑
  // 顺序有意：右键菜单会因**任意滚动**自动收起（这是真实行为，滚动时菜单就该收），
  // 而「按这个跑」会往日志追加并滚到底。先验菜单再验重跑，避免两者互相干扰。
  const wfCalls = window.__uiTest.wfCalls;
  const wfEntry = qa('#nav-primary button').find(b => (b.textContent || '').includes('工作流'));
  check('首屏有工作流入口', !!wfEntry && inside(wfEntry));
  wfEntry?.click();
  await sleep(160);
  const wfCard = q('#v-page.on #pv-body .wf-card');
  check('工作流在主区并高亮，不打开抽屉或空子栏', !!wfCard && wfCard.textContent.includes('订单缺口排查')
    && wfEntry.getAttribute('aria-current') === 'page' && !q('#pv-nav') && !visible(q('.rightbarCol')));
  check('工作流占用主区，窄窗也无横向溢出', inside(q('#pv-body'))
    && q('#pv-body').scrollWidth <= q('#pv-body').clientWidth + 1);
  q('#tb-back')?.click();
  check('顶栏返回同一主对话', visible(q('#input')) && q('#nav-primary [data-view=chat]').getAttribute('aria-current') === 'page');
  const wfSteps = wfCard ? wfCard.querySelectorAll('.wf-steps li').length : 0;
  check('步骤逐条可见', wfSteps === 2, String(wfSteps));
  check('工具与验收都显示', !!wfCard && wfCard.textContent.includes('read_text_file')
    && wfCard.textContent.includes('总缺口 75'));

  const anyEntry = qa('.entry').at(-1);
  anyEntry?.dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, clientX: 260, clientY: 240}));
  let menu = null;
  for (let i = 0; i < 20 && !menu; i++) {
    await sleep(30);
    const m = q('#ctx-root');
    if (m && m.classList.contains('open')) menu = m;
  }
  check('消息右键弹出菜单', !!menu,
    `entries=${qa('.entry').length}, root=${!!q('#ctx-root')}, cls=${(q('#ctx-root') || {}).className || ''}`);
  const saveItem = menu ? [...menu.querySelectorAll('button')]
    .find(n => (n.textContent || '').includes('存成工作流')) : null;
  check('菜单里有「存成工作流」', !!saveItem);
  saveItem?.click();
  await sleep(220);
  check('点它会真的发保存请求', wfCalls.some(c => c[0] === 'save'),
    JSON.stringify(wfCalls));
  document.body.dispatchEvent(new MouseEvent('pointerdown', {bubbles: true}));

  // 保存成功会再次打开面板 → 旧卡片引用已从 DOM 摘掉，必须重新取。
  const wfCard2 = q('#v-page.on #pv-body .wf-card');
  check('保存动作进入主区工作流，返回按钮保留', !!wfCard2 && visible(q('#tb-back')));
  const workflowHost = () => q('#v-page.on #pv-body');
  const setting = () => [...(workflowHost()?.querySelectorAll('.wf-actions button') || [])]
    .find(b => b.textContent === '工作流设置');
  const editor = () => workflowHost()?.querySelector('.wf-settings');
  setting()?.click();
  await sleep(90);
  let form = editor();
  check('设置留在原卡片，四项均可编辑', !!form && form.textContent.includes('企业名称')
    && form.textContent.includes('默认技能') && form.textContent.includes('工具权限')
    && visible(form.querySelector('[type=text]')) && form.closest('.wf-card') === wfCard2);
  if (form) {
    const textInputs = form.querySelectorAll('[type=text]');
    textInputs[0].value = '拒绝测试';
    form.querySelector('[type=submit]').click();
    await sleep(60);
    check('保存被拒时原地保留输入和错误原因', editor() === form && textInputs[0].value === '拒绝测试'
      && form.querySelector('[role=status]').textContent.includes('设置测试拒绝'));
    textInputs[0].value = '供应链缺口核验';
    textInputs[1].value = '验收企业';
    form.querySelector('textarea').value = '只计已确认订单';
    form.querySelector('[value=review-style]').click();
    const mode = form.querySelector('select'); mode.value = 'restrict'; mode.dispatchEvent(new Event('change'));
    form.querySelector('[value=read_text_file]').click();
    check('设置表单在窄窗不产生横向滚动', workflowHost().scrollWidth <= workflowHost().clientWidth + 1);
    form.querySelector('[type=submit]').click();
    await sleep(110);
    const update = wfCalls.filter(c => c[0] === 'update').at(-1)?.[1];
    check('保存只提交四项设置，不重写流程或历史', update?.name === '供应链缺口核验'
      && update.company.name === '验收企业' && update.company.context === '只计已确认订单'
      && update.default_skills.join() === 'review-style' && update.permissions.tools.join() === 'read_text_file'
      && !('steps' in update) && !('runs' in update));
    check('重新加载的卡片显示新名称且保留步骤', workflowHost().querySelector('.wf-head b').textContent === '供应链缺口核验'
      && workflowHost().querySelectorAll('.wf-steps li').length === wfSteps);
    q('#tb-back')?.click(); wfEntry?.click(); await sleep(90);
    setting()?.click(); await sleep(90);
    form = editor();
    check('退出并重新打开，企业、默认技能和权限都回填', !!form && form.querySelectorAll('[type=text]')[1].value === '验收企业'
      && form.querySelector('textarea').value === '只计已确认订单' && form.querySelector('[value=review-style]').checked
      && form.querySelector('select').value === 'restrict' && form.querySelector('[value=read_text_file]').checked
      && !form.querySelector('[value="data.csv_summary"]').checked);
    form?.querySelector('input') && (form.querySelector('input').value = '不保存此名');
    form?.querySelector('.wf-actions [type=button]').click();
    check('取消编辑不覆盖已保存值，可继续重跑', !editor() && workflowHost().querySelector('.wf-head b').textContent === '供应链缺口核验');
  }
  const runBtn = workflowHost()?.querySelector('.wf-card .wf-actions .wf-run');
  check('有「按这个跑」按钮', !!runBtn && visible(runBtn), runBtn ? '存在' : '不存在');
  runBtn?.click();
  await sleep(320);
  const runCall = wfCalls.find(c => c[0] === 'run');
  check('重跑请求带工作流、会话及轮次编号', !!runCall && runCall[1].id === 'wf-test01'
    && runCall[1].session_id && runCall[1].turn_id.startsWith('wf-'), JSON.stringify(runCall || null));
  if (runCall) {
    const turnId = runCall[1].turn_id;
    check('连接标识与重跑请求一致', new URL(ws().url).searchParams.get('uid') === runCall[1].uid);
    ws().emit({type:'reply', reply_to:'wf-other', text:'不属于本轮的工作流结果'});
    ws().emit({type:'ack', reply_to:turnId, text:'收到，正在处理…'});
    check('回执不是工作流验收', !document.body.innerText.includes('工作流验收通过。'));
    ws().emit({type:'reply', reply_to:turnId, text:'本轮工作流结果',
      meta:{workflow_run:{passed:true, recorded:true, outcome:'returned'}}});
    await sleep(120);
    check('只显示匹配轮次的工作流结果', document.body.innerText.includes('本轮工作流结果')
      && !document.body.innerText.includes('不属于本轮的工作流结果'));
    check('工作流终态显示确定性验收', document.body.innerText.includes('工作流验收通过。'));
    window.__uiTest.fastWorkflow = true;
    wfEntry?.click();
    await sleep(100);
    q('#pv-body .wf-run')?.click();
    await sleep(140);
    check('终态早于 HTTP 响应也不会丢失', document.body.innerText.includes('快速重跑结果'));
  }

  const connector = q('#nav-primary [data-view=mcp]');
  check('连接器入口可达', inside(connector));
  connector?.click();
  await sleep(60);
  const pageText = () => q('#pv-body')?.innerText || '';
  const section = key => q(`[data-connector-section="${key}"]`);
  const connectorButton = text => qa('#pv-body button').find(x => x.textContent.trim() === text);
  check('连接器默认只加载账号区', connector.getAttribute('aria-current') === 'page' && pageText().includes('GitHub')
    && !window.__connectorCalls.includes('/api/mail') && !window.__connectorCalls.includes('/api/mcp/presets'));
  connectorButton('生成授权设备码')?.click();
  await sleep(60);
  const auth = q('#pv-body a[href="https://github.com/login/device"]');
  check('设备码原地显示，授权链接必须由用户主动打开', !!auth && auth.target === '_blank'
    && pageText().includes('ABCD-EFGH') && window.__popupCount === 0 && window.__connectorCalls.includes('/api/connectors/start'));
  section('mail')?.click();
  await sleep(60);
  const testMail = () => connectorButton('连接自测');
  check('邮箱未配置时不能自测', pageText().includes('未配置') && testMail()?.disabled && !q('#pv-body a[href="https://github.com/login/device"]'));
  const account = q('#pv-body input[placeholder^="邮箱账号"]');
  const pass = q('#pv-body input[type=password]');
  if (account && pass) { account.value = 'test@qq.com'; pass.value = 'mock-only'; }
  connectorButton('保存')?.click();
  await sleep(60);
  check('保存邮箱不会冒充连接成功，也不会自动自测', pageText().includes('已配置，尚未自测') && !testMail()?.disabled
    && !window.__connectorCalls.includes('/api/mail/test') && !q('#pv-body input[type=password]')?.value);
  testMail()?.click();
  await sleep(60);
  check('自测失败明确显示', pageText().includes('上次自测未通过') && pageText().includes('登录被拒'));
  window.__mailTestOk = true;
  testMail()?.click();
  await sleep(60);
  check('自测通过显示两条协议结果，不触发发信', pageText().includes('上次自测通过') && pageText().includes('未发信')
    && !window.__connectorCalls.includes('/api/mail/send'));
  section('servers')?.click();
  await sleep(60);
  check('MCP 工具切换内容，不滚到账号或邮箱', section('servers')?.getAttribute('aria-pressed') === 'true'
    && !!q('#pv-body .mcp-diagnostics') && !q('#pv-body input[type=password]') && window.__connectorCalls.includes('/api/mcp/presets'));
  check('连接器分类按钮完整可见，内容没有横向滚动', qa('.connector-sections button').every(inside)
    && q('#pv-body').scrollWidth <= q('#pv-body').clientWidth + 1);
  q('#tb-back')?.click();
  check('连接器返回后原对话仍在', visible(q('#input')) && !!q('#v-chat .entry'));

  const errors = [window.__probeError, ...(window.__uiErrors || [])].filter(Boolean);
  const passed = checks.every(x => x.pass) && errors.length === 0;
  const result = {pass: passed, transport: 'FakeWebSocket + fetch stub；不是实机 server',
    scope: '生产页面真实 DOM；使用模拟后端', viewport: {width:innerWidth,height:innerHeight,dpr:devicePixelRatio}, checks, errors};
  const output = document.getElementById('test-output') || document.body.appendChild(document.createElement('pre'));
  output.id = 'test-output'; output.hidden = true; output.textContent = JSON.stringify(result);
  window.__uiTest.result = result;
})();
</script>
<pre id="test-output" hidden></pre>
<script>
window.addEventListener('error', e => { (window.__uiErrors ||= []).push(String(e.message || e.error)); });
</script>
"""
    anchor = "startServerAuth(startAgentTeamApp);"
    closure = "  showEmptyChat();\n})();\n}"
    if source.count(anchor) != 1 or source.count(closure) != 1:
        raise ValueError('未找到唯一的生产页面测试接线点')
    source = source.replace(closure, "  window.__stepProbe = {mergeSteps, showPending, applyProgressDom, clearPending};\n" + closure, 1)
    injected = prelude + source.replace("</body>", harness + "</body>", 1)
    path.write_text(injected, encoding="utf-8")


def run_edge(edge: str, page: Path, profile: Path, *, shot: str = '', size: str = '1440,900') -> subprocess.CompletedProcess:
    profile.mkdir(parents=True, exist_ok=True)
    command = [edge, '--headless=new', '--disable-gpu', '--hide-scrollbars', '--inprivate',
               '--disable-background-networking', '--disable-component-update', '--no-first-run',
               f'--user-data-dir={profile}', f'--window-size={size}', '--virtual-time-budget=12000']
    if shot:
        command.append(f"--screenshot={SCREENSHOTS[shot]}")
    else:
        command.append("--dump-dom")
    command.append(page.as_uri() + (f"#shot-{shot}" if shot else "#headless-acceptance"))
    return subprocess.run(command, capture_output=True, timeout=180)


def main() -> int:
    OUTPUTS.mkdir(parents=True, exist_ok=True)
    if not PRODUCTION.is_file():
        raise FileNotFoundError(f"生产 HTML 不存在: {PRODUCTION}")
    edge = find_edge()
    source = PRODUCTION.read_text(encoding='utf-8')
    checks, errors, viewports = [], [], []
    with (tempfile.TemporaryDirectory(prefix='agentteam-ui-edge-') as profile_dir,
          tempfile.NamedTemporaryFile(prefix='AgentTeam-ui-', suffix='.html', dir=OUTPUTS, delete=False) as handle):
        profile = Path(profile_dir)
        temp_html = Path(handle.name)
        handle.close()
        collect_checks(source, temp_html, profile, edge, checks, errors, viewports)
    result = {'pass': bool(checks) and len(viewports) == 2 and not errors and all(x['pass'] for x in checks),
              'transport': '模拟后端；不进行真实模型调用', 'scope': 'Edge 运行生产页面 DOM 与交互',
              'viewports': viewports, 'checks': checks, 'errors': errors}
    RESULT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    passed = sum(bool(item['pass']) for item in checks)
    print(f"{'PASS' if result['pass'] else 'FAIL'} {passed}/{len(checks)}", viewports)
    for item in checks:
        if not item['pass']:
            print(f"FAIL {item['viewport']} {item['name']}: {item['detail']}")
    for err in errors:
        print(err)
    return 0 if result['pass'] else 1


def collect_checks(source, temp_html, profile, edge, checks, errors, viewports):
    try:
        make_probe(source, temp_html)
        for label, size in [('桌面', '1440,900'), ('窄窗口', '540,740')]:
            dump = run_edge(edge, temp_html, profile, size=size)
            parser = OutputParser()
            parser.feed(dump.stdout.decode('utf-8', 'replace'))
            raw = ''.join(parser.parts).strip()
            if not raw or dump.returncode:
                errors.append(label + '无头验收未输出：' + dump.stderr.decode('utf-8', 'replace')[-1800:])
                continue
            data = json.loads(raw)
            viewports.append(data.get('viewport', {}))
            errors.extend(f'{label}：{err}' for err in data.get('errors', []))
            checks.extend({**item, 'viewport': label} for item in data.get('checks', []))
        for shot_name, shot_path in SCREENSHOTS.items():
            size = '540,740' if shot_name == 'narrow' else '1440,900'
            shot_path.unlink(missing_ok=True)
            shot = run_edge(edge, temp_html, profile, shot=shot_name, size=size)
            if shot.returncode or not shot_path.is_file() or not shot_path.stat().st_size:
                errors.append(f'{shot_name} 截图失败：' + shot.stderr.decode('utf-8', 'replace')[-1800:])
    finally:
        temp_html.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        failure = {"pass": False, "transport": "FakeWebSocket + fetch stub；不是实机 server",
                   "scope": "仅验证生产 HTML 的真实 DOM/UI 处理链；backend 已另测真实 app",
                   "checks": [], "errors": [repr(exc)]}
        OUTPUTS.mkdir(parents=True, exist_ok=True)
        RESULT_JSON.write_text(json.dumps(failure, ensure_ascii=False, indent=2), encoding="utf-8")
        print("FAIL")
        raise
