const puppeteer = require('puppeteer-core');
const fs = require('fs');

const BASE = process.env.WDA_BASE_URL || 'http://127.0.0.1:8860/';
const CHROME = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe';

(async () => {
  const browser = await puppeteer.launch({
    executablePath: CHROME, headless: 'new',
    userDataDir: 'D:/uitest/chrome-extreme-regression',
    args: ['--no-first-run', '--disable-sync', '--disable-extensions'],
  });
  const report = { base: BASE, checks: {}, failures: [] };
  try {
    const page = await browser.newPage();
    await page.setViewport({ width: 1440, height: 960 });
    await page.evaluateOnNewDocument(() => {
      window.__extremeTasks = [];
      new PerformanceObserver(list => { for (const entry of list.getEntries()) window.__extremeTasks.push(Math.round(entry.duration)); }).observe({ type: 'longtask', buffered: true });
      const Original = window.WebSocket;
      window.WebSocket = class extends Original { constructor(...args) { super(...args); window.__extremeSocket = this; } };
    });
    await page.goto(BASE, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => window.__extremeSocket?.readyState === 1, { timeout: 15000 });
    await new Promise(resolve => setTimeout(resolve, 1500));

    report.checks.longReply = await page.evaluate(async () => {
      const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
      window.__extremeTasks = [];
      const text = '超长回复性能测试。'.repeat(50000);
      const start = performance.now();
      window.__extremeSocket.onmessage({ data: JSON.stringify({ type: 'reply', text, meta: {}, ts: Date.now() / 1000 }) });
      const dispatchMs = Math.round((performance.now() - start) * 10) / 10;
      await wait(400);
      const lazy = !!document.querySelector('#log .long-content');
      const initialChars = document.querySelector('#log .entry:last-child .body')?.textContent.length || 0;
      if (lazy) document.querySelector('#log .long-content summary').click();
      await wait(400);
      return { chars: text.length, dispatchMs, longTasks: window.__extremeTasks, lazy, initialChars, expandedChars: document.querySelector('#log .long-content-body')?.textContent.length || 0 };
    });

    report.checks.maxTrajectory = await page.evaluate(async () => {
      const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
      window.__extremeSocket.send = () => {};
      const input = document.querySelector('#input');
      input.value = '轨迹压力'; input.dispatchEvent(new Event('input', { bubbles: true }));
      document.querySelector('#send').click();
      await wait(80); window.__extremeTasks = [];
      const emit = value => window.__extremeSocket.onmessage({ data: JSON.stringify({ type: 'progress', session: window.__activeSessionId(), ...value }) });
      const start = performance.now();
      for (let i = 0; i < 300; i++) {
        emit({ kind: 'thinking', text: `思考${i}` });
        emit({ kind: 'tool_start', id: `x-${i}`, label: `工具${i}`, name: 'system_info' });
        emit({ kind: 'tool_end', id: `x-${i}`, ok: true, summary: '完成', ms: 1 });
      }
      const dispatchMs = Math.round((performance.now() - start) * 10) / 10;
      await wait(700);
      return { dispatchMs, longTasks: window.__extremeTasks, rows: document.querySelectorAll('#pending-steps .step-run').length, running: document.querySelectorAll('#pending-steps .step-run.running').length };
    });

    report.checks.sessions500 = await page.evaluate(async () => {
      const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
      const original = window.fetch.bind(window);
      window.fetch = (...args) => {
        if (!String(args[0]).includes('/api/sessions?')) return original(...args);
        const items = Array.from({ length: 500 }, (_, i) => ({ session_id: `s-${i}`, title: `会话 ${i}`, count: i, last_active: Date.now() / 1000 - i }));
        return Promise.resolve(new Response(JSON.stringify({ ok: true, active: 's-0', items }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      };
      window.__extremeTasks = [];
      const start = performance.now();
      [...document.querySelectorAll('#rb-tabs button')].find(button => button.innerText.trim() === '会话')?.click();
      while (document.querySelectorAll('#sess-list .sess-row').length < 500) await wait(20);
      return { durationMs: Math.round(performance.now() - start), longTasks: window.__extremeTasks, rows: document.querySelectorAll('#sess-list .sess-row').length };
    });

    report.checks.files1000 = await page.evaluate(async () => {
      const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
      const original = window.fetch.bind(window);
      const state = await (await original('/api/state?uid=local-perf')).json();
      state.spaces.files = Array.from({ length: 1000 }, (_, i) => ({ rel: `file-${i}.txt`, name: `文件-${i}.txt`, size: i * 10 }));
      window.fetch = (...args) => String(args[0]).includes('/api/state')
        ? Promise.resolve(new Response(JSON.stringify(state), { status: 200, headers: { 'Content-Type': 'application/json' } }))
        : original(...args);
      window.__extremeTasks = [];
      window.__extremeSocket.onopen();
      await wait(300);
      const start = performance.now();
      [...document.querySelectorAll('#nav .sb-panelrow')].find(row => row.dataset.view === 'library')?.click();
      while (document.querySelectorAll('#v-page .lib-files .file').length < 1000) await wait(20);
      return { durationMs: Math.round(performance.now() - start), longTasks: window.__extremeTasks, rows: document.querySelectorAll('#v-page .lib-files .file').length };
    });

    if (!report.checks.longReply.lazy || report.checks.longReply.initialChars >= report.checks.longReply.chars) report.failures.push('超长回复未按需展开');
    if (report.checks.longReply.expandedChars < report.checks.longReply.chars) report.failures.push('超长回复展开内容不完整');
    if (report.checks.longReply.longTasks.some(value => value > 100)) report.failures.push('超长回复初始渲染长任务');
    if (report.checks.maxTrajectory.dispatchMs > 50 || report.checks.maxTrajectory.longTasks.some(value => value > 100)) report.failures.push('极限轨迹长任务');
    if (report.checks.maxTrajectory.running !== 0) report.failures.push('极限轨迹有未完成工具');
    if (report.checks.sessions500.longTasks.some(value => value > 100)) report.failures.push('500 会话长任务');
    if (report.checks.files1000.longTasks.some(value => value > 100)) report.failures.push('1000 文件长任务');
    fs.writeFileSync('D:/uitest/extreme-regression.json', JSON.stringify(report, null, 2));
    console.log(JSON.stringify(report, null, 2));
    if (report.failures.length) process.exitCode = 1;
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
