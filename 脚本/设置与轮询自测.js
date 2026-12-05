const puppeteer = require('puppeteer-core');
const fs = require('fs');

const BASE = process.env.WDA_BASE_URL || 'http://127.0.0.1:8860/';
const CHROME = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const OUTPUT = process.env.WDA_AUDIT_OUTPUT || 'D:/uitest/settings-poll-regression.json';
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

(async () => {
  const browser = await puppeteer.launch({
    executablePath: CHROME, headless: 'new',
    userDataDir: 'D:/uitest/chrome-settings-poll-regression',
    args: ['--no-first-run', '--disable-sync', '--disable-extensions'],
  });
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(String(error)));
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
  await page.setViewport({ width: 1440, height: 960 });
  const report = { base: BASE, checks: {}, failures: [] };
  const check = (name, ok, detail) => {
    report.checks[name] = { ok, detail };
    if (!ok) report.failures.push(name);
  };
  try {
    await page.goto(BASE, { waitUntil: 'domcontentloaded' });
    await page.evaluate(() => {
      window.__auditJson = value => new Response(JSON.stringify(value), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    });
    await page.waitForSelector('#nav .sb-panelrow[data-view="settings"]');
    await wait(600);
    await page.evaluate(() => document.querySelector('#nav .sb-panelrow[data-view="settings"]').click());
    await page.waitForSelector('#sm-provider');

    const fields = await page.evaluate(() => ({
      internai: [...document.querySelectorAll('#sm-provider option')].some(o => o.value === 'internai'),
      baseUrl: !!document.querySelector('#sm-base-url'),
      test: !!document.querySelector('#sm-test'),
    }));
    check('书生预设、Base URL、能力自测齐全', fields.internai && fields.baseUrl && fields.test, fields);

    await page.evaluate(() => {
      const select = document.querySelector('#sm-provider');
      select.value = 'custom'; select.dispatchEvent(new Event('change'));
      document.querySelector('#sm-base-url').value = 'https://example.invalid/v1';
      document.querySelector('#sm-model-custom').value = 'sage-a1.5';
      document.querySelector('#sm-key').value = 'sk-ui-test-not-real';
      window.__settingsBody = null; window.__testBody = null;
      const original = window.fetch.bind(window);
      window.fetch = async (input, init = {}) => {
        const url = String(input.url || input);
        if (url.includes('/api/settings') && init.method === 'POST') {
          window.__settingsBody = JSON.parse(init.body);
          return window.__auditJson({ ok: true });
        }
        if (url.includes('/api/ai/test')) {
          window.__testBody = JSON.parse(init.body);
          return window.__auditJson({ ok: true, checks: { chat: true, json: true, tools: true }, reasoning_chars: 20, latency_ms: 123 });
        }
        return original(input, init);
      };
    });
    await page.click('#sm-save');
    await wait(150);
    const saved = await page.evaluate(() => ({
      body: window.__settingsBody, key: document.querySelector('#sm-key').value,
    }));
    check('自定义 Base URL 进入真实保存请求',
      saved.body?.ai?.base_url === 'https://example.invalid/v1' && saved.body?.ai?.model === 'sage-a1.5', saved.body);
    check('保存后清空 Key 输入', saved.key === '', saved.key);

    await page.evaluate(() => {
      const select = document.querySelector('#sm-provider');
      select.value = 'custom'; select.dispatchEvent(new Event('change'));
      document.querySelector('#sm-base-url').value = 'https://example.invalid/v1';
      document.querySelector('#sm-model-custom').value = 'sage-a1.5';
      document.querySelector('#sm-key').value = 'sk-ui-test-not-real';
    });
    await page.click('#sm-test');
    await wait(150);
    const tested = await page.evaluate(() => ({
      body: window.__testBody, key: document.querySelector('#sm-key').value,
      disabled: document.querySelector('#sm-test').disabled,
      text: document.querySelector('#sm-test-out').textContent,
    }));
    check('能力自测使用临时表单配置',
      tested.body?.base_url === 'https://example.invalid/v1' && tested.body?.model === 'sage-a1.5', tested.body);
    check('能力自测清 Key 并恢复按钮', tested.key === '' && !tested.disabled, tested);
    check('三项能力结果显示到界面',
      /通过 · 对话/.test(tested.text) && /通过 · 工具调用/.test(tested.text), tested.text);

    await page.evaluate(() => {
      const original = window.fetch.bind(window);
      window.fetch = (input, init = {}) => {
        const url = String(input.url || input);
        if (url.includes('/api/wechat/qr/start')) return Promise.resolve(window.__auditJson({ status: 'wait', message: '测试二维码' }));
        if (url.includes('/api/wechat/qr/status')) return Promise.resolve(window.__auditJson({ status: 'idle', message: '测试' }));
        return original(input, init);
      };
    });
    await page.evaluate(() => document.querySelector('#nav .sb-panelrow[data-view="wechat"]').click());
    await page.waitForSelector('#qr-start');
    await wait(250);
    await page.evaluate(() => {
      window.__pollActive = 0; window.__pollMax = 0; window.__pollCalls = 0;
      const original = window.fetch.bind(window);
      window.fetch = (input, init = {}) => {
        const url = String(input.url || input);
        if (!url.includes('/api/wechat/qr/status')) return original(input, init);
        window.__pollCalls += 1; window.__pollActive += 1;
        window.__pollMax = Math.max(window.__pollMax, window.__pollActive);
        return new Promise(resolve => setTimeout(() => {
          window.__pollActive -= 1;
          resolve(window.__auditJson({ status: 'wait', message: '测试二维码' }));
        }, 3000));
      };
    });
    await page.click('#qr-start');
    await wait(5200);
    const qr = await page.evaluate(() => ({ max: window.__pollMax, calls: window.__pollCalls }));
    check('微信主视图轮询存活且慢请求不重叠', qr.max === 1 && qr.calls === 1, qr);

    await page.evaluate(() => {
      const original = window.fetch.bind(window);
      window.fetch = (input, init = {}) => {
        const url = String(input.url || input);
        if (!url.includes('/api/forum?')) return original(input, init);
        return Promise.resolve(window.__auditJson({ ok: true, mounted: true, budget: 60, speakers: [], rooms: [{
          id: 'perf-room', topic: '轮询性能测试', status: 'running', alive: true,
          phase: 'answer', updated_at: Date.now() / 1000,
        }] }));
      };
    });
    await page.evaluate(() => document.querySelector('#nav .sb-panelrow[data-view="forum"]').click());
    await page.waitForSelector('#forum-list');
    await wait(250);
    await page.evaluate(() => {
      window.__pollActive = 0; window.__pollMax = 0; window.__pollCalls = 0;
      const original = window.fetch.bind(window);
      window.fetch = (input, init = {}) => {
        const url = String(input.url || input);
        if (!url.includes('/api/forum?')) return original(input, init);
        window.__pollCalls += 1; window.__pollActive += 1;
        window.__pollMax = Math.max(window.__pollMax, window.__pollActive);
        return new Promise(resolve => setTimeout(() => {
          window.__pollActive -= 1;
          resolve(window.__auditJson({ ok: true, mounted: true, budget: 60, speakers: [], rooms: [{
            id: 'perf-room', topic: '轮询性能测试', status: 'running', alive: true,
            phase: 'answer', updated_at: Date.now() / 1000,
          }] }));
        }, 6000));
      };
    });
    await wait(7200);
    const forum = await page.evaluate(() => ({ max: window.__pollMax, calls: window.__pollCalls }));
    check('聊天室主视图轮询存活且慢请求不重叠', forum.max === 1 && forum.calls === 1, forum);

    await page.evaluate(() => {
      const original = window.fetch.bind(window);
      window.fetch = (input, init = {}) => {
        const url = String(input.url || input);
        if (url.includes('/api/connectors') && !url.includes('/api/connectors/')) {
          return Promise.resolve(window.__auditJson({ ok: true, providers: [{
            key: 'github', name: 'GitHub', kind: 'token', connected: false, ask_client_id: false,
          }] }));
        }
        if (url.includes('/api/connectors/token')) return Promise.reject(new Error('模拟断网'));
        return original(input, init);
      };
    });
    await page.evaluate(() => document.querySelector('#nav .sb-panelrow[data-view="mcp"]').click());
    await page.waitForFunction(() => [...document.querySelectorAll('#v-page button')].some(b => b.textContent === '保存并验证'));
    await page.evaluate(() => {
      const button = [...document.querySelectorAll('#v-page button')].find(b => b.textContent === '保存并验证');
      button.parentElement.querySelector('input').value = 'ghp-ui-test-not-real';
      button.click();
    });
    await wait(200);
    const token = await page.evaluate(() => {
      const button = [...document.querySelectorAll('#v-page button')].find(b => b.textContent === '保存并验证');
      return {
        disabled: button.disabled, value: button.parentElement.querySelector('input').value,
        text: button.parentElement.textContent,
      };
    });
    check('令牌验证断网后恢复按钮并清空凭据',
      !token.disabled && token.value === '' && /没发出去/.test(token.text), token);

    await page.evaluate(() => {
      const original = window.fetch.bind(window);
      window.fetch = (input, init = {}) => {
        const url = String(input.url || input);
        if (url.includes('/api/connectors') && !url.includes('/api/connectors/')) {
          return Promise.resolve(window.__auditJson({ ok: true, providers: [{
            key: 'github', name: 'GitHub', kind: 'token', connected: true,
            display: 'test-user', expired: false,
          }] }));
        }
        if (url.includes('/api/connectors/check')) return Promise.reject(new Error('模拟断网'));
        return original(input, init);
      };
      document.querySelector('#nav .sb-panelrow[data-view="employees"]').click();
    });
    await wait(100);
    await page.evaluate(() => document.querySelector('#nav .sb-panelrow[data-view="mcp"]').click());
    await page.waitForFunction(() => [...document.querySelectorAll('#v-page button')].some(b => b.textContent === '重新验证'));
    await page.evaluate(() => {
      [...document.querySelectorAll('#v-page button')].find(b => b.textContent === '重新验证').click();
    });
    await wait(150);
    const recheck = await page.evaluate(() => {
      const button = [...document.querySelectorAll('#v-page button')].find(b => b.textContent === '重新验证');
      return { disabled: button.disabled, text: button.parentElement.parentElement.textContent };
    });
    check('已连接账号重验断网后恢复按钮',
      !recheck.disabled && /没发出去/.test(recheck.text), recheck);
    check('浏览器无脚本错误', errors.length === 0, errors);
  } finally {
    const safe = JSON.stringify(report, null, 2)
      .replaceAll('sk-ui-test-not-real', '[FAKE]')
      .replaceAll('ghp-ui-test-not-real', '[FAKE]');
    fs.writeFileSync(OUTPUT, safe);
    console.log(safe);
    await browser.close();
  }
  if (report.failures.length) process.exitCode = 1;
})().catch(error => { console.error(error); process.exit(1); });
