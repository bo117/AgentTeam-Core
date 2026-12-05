const puppeteer = require('puppeteer-core');
const fs = require('fs');

const BASE = process.env.WDA_BASE_URL || 'http://127.0.0.1:8860/';
const CHROME = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

async function openPage(browser) {
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(String(error)));
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
  page.__auditErrors = errors;
  await page.setViewport({ width: 1440, height: 960 });
  await page.evaluateOnNewDocument(() => {
    window.__perfTasks = [];
    window.__perfMutations = {};
    window.__activeState = 0;
    window.__maxState = 0;
    window.__stateDurations = [];
    window.__sessionCalls = 0;
    new PerformanceObserver(list => {
      for (const entry of list.getEntries()) window.__perfTasks.push(Math.round(entry.duration));
    }).observe({ type: 'longtask', buffered: true });
    const OriginalSocket = window.WebSocket;
    window.WebSocket = class extends OriginalSocket {
      constructor(...args) { super(...args); window.__perfSocket = this; }
    };
    const originalFetch = window.fetch.bind(window);
    window.fetch = async (...args) => {
      const url = String(args[0]);
      if (url.includes('/api/sessions')) window.__sessionCalls += 1;
      if (!url.includes('/api/state')) return originalFetch(...args);
      const started = performance.now();
      window.__activeState += 1;
      window.__maxState = Math.max(window.__maxState, window.__activeState);
      try { return await originalFetch(...args); }
      finally { window.__activeState -= 1; window.__stateDurations.push(performance.now() - started); }
    };
    document.addEventListener('DOMContentLoaded', () => {
      for (const selector of ['#sess-list', '#nav', '#tb-tabs']) {
        const target = document.querySelector(selector);
        if (!target) continue;
        window.__perfMutations[selector] = 0;
        new MutationObserver(records => { window.__perfMutations[selector] += records.length; })
          .observe(target, { childList: true, subtree: true, characterData: true });
      }
    });
  });
  await page.goto(BASE, { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('#input');
  await page.waitForFunction(() => window.__perfSocket?.readyState === 1, { timeout: 15000 });
  await wait(2500);
  return page;
}

(async () => {
  const browser = await puppeteer.launch({
    executablePath: CHROME, headless: 'new',
    userDataDir: 'D:/uitest/chrome-performance-regression',
    args: ['--no-first-run', '--disable-sync', '--disable-extensions'],
  });
  const report = { base: BASE, checks: {} };
  try {
    const page = await openPage(browser);
    report.checks.stableDom = await page.evaluate(async () => {
      const nav = document.querySelector('#nav .sb-panelrow[data-view="employees"]');
      const top = document.querySelector('#tb-tabs');
      const sessions = document.querySelector('#sess-list');
      const before = window.__perfMutations['#sess-list'];
      await new Promise(resolve => setTimeout(resolve, 6500));
      return {
        navStable: document.querySelector('#nav .sb-panelrow[data-view="employees"]') === nav,
        topbarStable: document.querySelector('#tb-tabs') === top,
        sessionMutations: window.__perfMutations['#sess-list'] - before,
        sessionRequests: window.__sessionCalls,
      };
    });

    report.checks.singleFlight = await page.evaluate(async () => {
      window.__maxState = 0;
      for (let i = 0; i < 6; i++) window.__perfSocket.onopen();
      await new Promise(resolve => setTimeout(resolve, 2200));
      return { maxConcurrent: window.__maxState };
    });

    report.checks.stateLatency = await page.evaluate(async () => {
      const values = [];
      for (let i = 0; i < 5; i++) {
        const start = performance.now();
        await fetch('/api/state?uid=local-perf');
        values.push(performance.now() - start);
      }
      values.sort((a, b) => a - b);
      return { medianMs: Math.round(values[2] * 10) / 10 };
    });

    report.checks.visibilityPause = await page.evaluate(async () => {
      const before = window.__stateDurations.length;
      const original = Object.getOwnPropertyDescriptor(document, 'hidden');
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
      document.dispatchEvent(new Event('visibilitychange'));
      await new Promise(resolve => setTimeout(resolve, 5500));
      const paused = window.__stateDurations.length - before;
      if (original) Object.defineProperty(document, 'hidden', original);
      else delete document.hidden;
      document.dispatchEvent(new Event('visibilitychange'));
      return { pausedRequests: paused };
    });

    report.checks.rapidNavigation = await page.evaluate(async () => {
      window.__perfTasks = [];
      const views = [...document.querySelectorAll('#nav .sb-panelrow')].map(row => row.dataset.view);
      for (let cycle = 0; cycle < 4; cycle++) {
        for (const view of views) {
          [...document.querySelectorAll('#nav .sb-panelrow')].find(row => row.dataset.view === view)?.click();
          await new Promise(resolve => setTimeout(resolve, 20));
        }
      }
      await new Promise(resolve => setTimeout(resolve, 500));
      return { longTasks: window.__perfTasks, active: document.querySelector('.view.on')?.id };
    });

    report.checks.stream = await page.evaluate(async () => {
      window.__perfSocket.send = () => {};
      const input = document.querySelector('#input');
      input.value = '流式性能回归';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      document.querySelector('#send').click();
      await new Promise(resolve => setTimeout(resolve, 80));
      window.__perfTasks = [];
      const emit = value => window.__perfSocket.onmessage({ data: JSON.stringify({ type: 'progress', session: window.__activeSessionId(), ...value }) });
      const start = performance.now();
      for (let i = 0; i < 120; i++) emit({ kind: 'thinking', text: `思考片段${i}。` });
      for (let i = 0; i < 40; i++) {
        emit({ kind: 'note', text: `过程${i}` });
        emit({ kind: 'tool_start', id: `perf-${i}`, label: `工具${i}`, name: 'system_info' });
        emit({ kind: 'tool_end', id: `perf-${i}`, ok: true, summary: '完成', ms: 2 });
      }
      const dispatchMs = Math.round((performance.now() - start) * 10) / 10;
      await new Promise(resolve => setTimeout(resolve, 500));
      return {
        dispatchMs,
        longTasks: window.__perfTasks,
        toolRows: document.querySelectorAll('#pending-steps .step-run').length,
        completedRows: document.querySelectorAll('#pending-steps .step-run.ok').length,
        runningRows: document.querySelectorAll('#pending-steps .step-run.running').length,
      };
    });

    const sessionCount = await page.$$eval('.sess-item', items => items.length);
    if (sessionCount < 2) throw new Error('性能回归需要至少两个会话，请使用隔离测试实例。');
    report.checks.history = await page.evaluate(async () => {
      const original = window.fetch.bind(window);
      window.fetch = (...args) => {
        if (!String(args[0]).includes('/api/sessions/detail')) return original(...args);
        const history = Array.from({ length: 500 }, (_, i) => ({ role: i % 2 ? 'assistant' : 'user', content: `历史消息 ${i}：**性能回归**。\n\n- 第一项\n- 第二项` }));
        return Promise.resolve(new Response(JSON.stringify({ ok: true, session: { session_id: 'perf-history', title: '500 条历史', updated_at: Date.now() / 1000 }, history }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      };
      window.__perfTasks = [];
      const start = performance.now();
      [...document.querySelectorAll('.sess-item')][1].click();
      while (document.querySelectorAll('#log .entry').length < 500) await new Promise(resolve => setTimeout(resolve, 20));
      return { durationMs: Math.round(performance.now() - start), longTasks: window.__perfTasks, entries: document.querySelectorAll('#log .entry').length };
    });

    const failures = [];
    if (!report.checks.stableDom.navStable || !report.checks.stableDom.topbarStable) failures.push('DOM 不稳定');
    if (report.checks.stableDom.sessionMutations > 2) failures.push('会话列表重复重建');
    if (report.checks.stableDom.sessionRequests !== 0) failures.push('轮询仍重复请求会话列表');
    if (report.checks.singleFlight.maxConcurrent > 1) failures.push('状态请求并发重叠');
    if (report.checks.stateLatency.medianMs > 120) failures.push('状态接口延迟过高');
    if (report.checks.visibilityPause.pausedRequests !== 0) failures.push('隐藏页面仍轮询');
    if (report.checks.rapidNavigation.longTasks.some(x => x > 100)) failures.push('快速导航长任务');
    if (page.__auditErrors.length) failures.push('浏览器错误: ' + page.__auditErrors[0]);
    if (report.checks.stream.dispatchMs > 50 || report.checks.stream.longTasks.some(x => x > 100)) failures.push('流式渲染长任务');
    if (report.checks.stream.toolRows !== 40 || report.checks.stream.completedRows !== 40 || report.checks.stream.runningRows !== 0) failures.push('流式工具配对错误');
    if (report.checks.history.longTasks.some(x => x > 100)) failures.push('历史加载长任务');
    report.failures = failures;
    fs.writeFileSync('D:/uitest/performance-regression.json', JSON.stringify(report, null, 2));
    console.log(JSON.stringify(report, null, 2));
    if (failures.length) process.exitCode = 1;
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
