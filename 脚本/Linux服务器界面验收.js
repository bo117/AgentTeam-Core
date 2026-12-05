const puppeteer = require(process.env.PUPPETEER_MODULE || 'D:/uitest/node_modules/puppeteer-core');
const fs = require('fs');
const path = require('path');

const BASE = process.env.WDA_BASE_URL || 'http://127.0.0.1:18848/';
const TOKEN = process.env.WDA_TEST_TOKEN || 'server-browser-test-token-0123456789abcdef';
const CHROME = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const OUT = process.env.WDA_SCREENSHOT_DIR || 'D:/uitest/agentteam-server-browser';
fs.mkdirSync(OUT, { recursive: true });
const results = [];
const check = (name, pass, detail = '') => {
  results.push({ name, pass: Boolean(pass), detail });
  if (!pass) throw new Error(`${name}: ${detail}`);
};

(async () => {
  const browser = await puppeteer.launch({
    executablePath: CHROME,
    headless: 'new',
    userDataDir: path.join(OUT, 'chrome-server-auth-test'),
    args: ['--no-first-run', '--disable-sync', '--disable-extensions'],
  });
  try {
    const context = await browser.createBrowserContext();
    const page = await context.newPage();
    const errors = [];
    const httpErrors = [];
    page.on('pageerror', error => errors.push(String(error)));
    page.on('response', response => { if (response.status() >= 400) httpErrors.push({ status: response.status(), url: response.url() }); });
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
    await page.setViewport({ width: 1440, height: 960 });
    await page.goto(BASE, { waitUntil: 'networkidle0' });
    await page.waitForSelector('#server-auth-overlay');
    check('server login screen appears', await page.$eval('#server-auth-title', node => node.textContent === '登录你的工作台'));
    check('background is hidden while unauthenticated', await page.evaluate(() => {
      const shell = document.querySelector('#frame');
      return shell && getComputedStyle(shell).visibility === 'hidden';
    }));
    const anonymous = await page.evaluate(async () => {
      const response = await fetch('/api/state');
      return response.status;
    });
    check('anonymous business API returns 401', anonymous === 401, String(anonymous));
    await page.screenshot({ path: path.join(OUT, 'server-login.png') });

    await page.type('#server-auth-token', 'wrong-token-0123456789-abcdefghijklmnop');
    await page.click('#server-auth-submit');
    await page.waitForFunction(() => document.querySelector('#server-auth-note').textContent.includes('不正确'));
    check('wrong token is rejected in browser', true);

    await page.$eval('#server-auth-token', node => { node.value = ''; });
    await page.type('#server-auth-token', TOKEN);
    await page.click('#server-auth-submit');
    await page.waitForFunction(() => !document.querySelector('#server-auth-overlay'), { timeout: 30000 });
    await page.waitForFunction(() => document.querySelectorAll('.sb-panelrow').length > 0, { timeout: 30000 });
    check('correct token opens workbench', true);
    if (await page.$('#ob-go')) {
      await page.click('#ob-go');
      await page.waitForFunction(() => !document.querySelector('#ob-go'));
    }
    check('token is not persisted in web storage', await page.evaluate(token => {
      return !JSON.stringify(localStorage).includes(token) && !JSON.stringify(sessionStorage).includes(token);
    }, TOKEN));

    const state = await page.evaluate(async () => {
      const response = await fetch('/api/state');
      const data = await response.json();
      return { status: response.status, ok: data.ok };
    });
    check('authenticated state API works', state.status === 200 && state.ok, JSON.stringify(state));
    const ws = await page.evaluate(url => new Promise(resolve => {
      const socket = new WebSocket(url);
      const timer = setTimeout(() => { socket.close(); resolve(false); }, 5000);
      socket.onopen = () => { clearTimeout(timer); socket.close(); resolve(true); };
      socket.onerror = () => { clearTimeout(timer); resolve(false); };
    }), BASE.replace(/^http/, 'ws') + 'ws');
    check('authenticated WebSocket connects', ws);
    await page.screenshot({ path: path.join(OUT, 'server-workbench.png') });

    await page.reload({ waitUntil: 'networkidle0' });
    await page.waitForFunction(() => !document.querySelector('#server-auth-overlay'));
    await page.waitForFunction(() => document.querySelectorAll('.sb-panelrow').length > 0);
    check('cookie restores login after reload', true);
    if (await page.$('#ob-go')) {
      await page.click('#ob-go');
      await page.waitForFunction(() => !document.querySelector('#ob-go'));
    }

    await page.evaluate(() => [...document.querySelectorAll('button.sb-panelrow')]
      .find(node => node.textContent.includes('数字员工')).click());
    await page.waitForSelector('#emp-tab-catalog');
    await page.click('#emp-tab-catalog');
    const catalog = await page.evaluate(async () => {
      const response = await fetch('/api/employee-presets?page_size=10');
      const data = await response.json();
      return { status: response.status, ok: data.ok, total: data.total, count: data.count, items: data.items.length, detail: data.detail };
    });
    check('1500-identity catalog works on server', catalog.status === 200 && catalog.ok && catalog.total === 1500 && catalog.count === 1500 && catalog.items === 10,
      JSON.stringify(catalog));
    try {
      await page.waitForFunction(() => window.__empCatalog && !window.__empCatalog.loading && window.__empCatalog.items.length > 0);
    } catch (error) {
      const diagnostic = await page.evaluate(() => ({
        state: window.__empCatalog,
        text: document.querySelector('#emp-catalog-results')?.textContent,
        count: document.querySelector('#emp-cat-count')?.textContent,
      }));
      console.error(JSON.stringify({ diagnostic, errors }, null, 2));
      await page.screenshot({ path: path.join(OUT, 'server-catalog-error.png') });
      throw error;
    }
    const catalogUi = await page.evaluate(() => ({
      cards: document.querySelectorAll('#emp-catalog-results .stf-card').length,
      text: document.querySelector('#emp-catalog-results').textContent.slice(0, 200),
      items: window.__empCatalog.items.length,
    }));
    await page.screenshot({ path: path.join(OUT, 'server-catalog.png') });
    check('identity catalog renders cards', catalogUi.cards > 0, JSON.stringify(catalogUi));

    await page.evaluate(async () => { await fetch('/api/auth/logout', { method: 'POST' }); });
    await page.reload({ waitUntil: 'networkidle0' });
    await page.waitForSelector('#server-auth-overlay');
    check('logout invalidates browser session', true);
    const unexpectedHttp = httpErrors.filter(item => !(item.status === 401 &&
      (item.url.endsWith('/api/state') || item.url.endsWith('/api/auth'))));
    const unexpectedConsole = errors.filter(message => message !==
      'Failed to load resource: the server responded with a status of 401 (Unauthorized)' || !httpErrors.length);
    check('no unexpected HTTP failures', unexpectedHttp.length === 0, JSON.stringify(unexpectedHttp));
    check('no browser errors', unexpectedConsole.length === 0, unexpectedConsole.join('\n'));

    fs.writeFileSync(path.join(OUT, 'server-auth-report.json'), JSON.stringify({ base: BASE, results, errors, httpErrors }, null, 2));
    console.log(JSON.stringify({ pass: results.length, results, errors, httpErrors }, null, 2));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
