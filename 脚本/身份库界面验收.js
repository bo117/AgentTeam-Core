const puppeteer = require('puppeteer-core');
const fs = require('fs');
const path = require('path');

const BASE = process.env.WDA_BASE_URL || 'http://127.0.0.1:8848/';
const CHROME = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const OUT = path.resolve(__dirname, '..', 'dist', '身份库验收');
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
    userDataDir: 'D:/uitest/chrome-employee-catalog-test',
    args: ['--no-first-run', '--disable-sync', '--disable-extensions'],
  });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
    await page.setViewport({ width: 1440, height: 960 });
    await page.goto(BASE, { waitUntil: 'networkidle0' });
    await page.waitForSelector('#input');
    if (await page.$('#ob-go')) await page.click('#ob-go');
    await new Promise(resolve => setTimeout(resolve, 200));
    await page.evaluate(() => [...document.querySelectorAll('button.sb-panelrow')].find(node => node.textContent.includes('数字员工')).click());
    await page.waitForSelector('#emp-tab-catalog');
    await page.click('#emp-tab-catalog');
    await page.waitForFunction(() => document.querySelectorAll('#emp-catalog-results .stf-card').length === 36);
    const api = await page.evaluate(async () => {
      const started = performance.now();
      const response = await fetch('/api/employee-presets?page_size=60');
      const data = await response.json();
      return { ok: response.ok && data.ok, count: data.count, total: data.total, items: data.items.length, ms: performance.now() - started };
    });
    check('catalog API returns 1500 identities', api.ok && api.count === 1500 && api.total === 1500 && api.items === 60, JSON.stringify(api));
    check('catalog search latency under 500ms', api.ms < 500, String(api.ms));
    await page.type('#emp-cat-search', '网络安全');
    await page.waitForFunction(() => document.querySelectorAll('#emp-catalog-results .stf-card').length === 10);
    check('catalog search narrows results', await page.$eval('#emp-cat-count', node => node.textContent.includes('10 / 1500')));
    await page.click('#emp-catalog-results .stf-card');
    await page.waitForSelector('#emp-cat-detail .emp-prompt pre');
    check('preset preview shows professional prompt', (await page.$eval('#emp-cat-detail .emp-prompt pre', node => node.textContent)).includes('执行纪律'));
    check('preset preview shows workflow and self-check', await page.evaluate(() => {
      const blocks = [...document.querySelectorAll('#emp-cat-detail .emp-playbook')];
      return blocks.length === 2 && blocks[0].querySelectorAll('li').length >= 5 && blocks[1].querySelectorAll('li').length >= 6;
    }));
    await page.click('#emp-cat-import');
    await page.waitForFunction(() => document.querySelector('#emp-cat-import')?.textContent === '已导入');
    check('one click import succeeds', true);
    await page.click('#emp-tab-mine');
    await page.waitForFunction(() => document.body.textContent.includes('网络安全专家·综合通用'));
    check('imported identity appears in my employees', true);
    await page.setViewport({ width: 760, height: 900 });
    await page.click('#emp-tab-catalog');
    await page.waitForSelector('#emp-cat-search');
    check('catalog usable on narrow screen', await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 2));
    await page.screenshot({ path: path.join(OUT, 'employee-catalog-760.png'), fullPage: true });
    check('no browser errors', errors.length === 0, errors.join('\n'));
    fs.writeFileSync(path.join(OUT, 'report.json'), JSON.stringify({ base: BASE, results, errors, api }, null, 2));
    console.log(JSON.stringify({ pass: results.length, results, errors, api }, null, 2));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
