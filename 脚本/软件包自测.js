const puppeteer = require('puppeteer-core');
const fs = require('fs');
const path = require('path');

const BASE = process.env.WDA_BASE_URL || 'http://127.0.0.1:8862/';
const CHROME = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const OUT = path.resolve(__dirname, '..', 'dist', '软件包验收');
fs.mkdirSync(OUT, { recursive: true });
const results = [];
const check = (name, pass, detail = '') => { results.push({ name, pass: Boolean(pass), detail }); if (!pass) throw new Error(`${name}: ${detail}`); };

(async () => {
  const browser = await puppeteer.launch({ executablePath: CHROME, headless: 'new', userDataDir: 'D:/uitest/chrome-agentteam-package-test', args: ['--no-first-run', '--disable-sync', '--disable-extensions'] });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
    await page.setViewport({ width: 1440, height: 920 });
    await page.goto(BASE, { waitUntil: 'networkidle0' });
    await page.waitForSelector('#input');
    if (await page.$('#ob-go')) await page.click('#ob-go');
    await new Promise(resolve => setTimeout(resolve, 200));
    check('packaged frontend loads', (await page.title()) === 'AgentTeam');
    check('version is 0.7.3', await page.evaluate(async () => {
      const response = await fetch('/api/state?uid=package-test');
      const data = await response.json();
      return data.ok && data.stats?.version === '0.7.3';
    }));
    const employeeHandle = await page.evaluateHandle(() => [...document.querySelectorAll('button.sb-panelrow')].find(node => node.textContent.includes('数字员工')));
    const employeeElement = employeeHandle.asElement();
    await employeeElement.click();
    await new Promise(resolve => setTimeout(resolve, 250));
    check('employee view opens', await page.evaluate(() => document.body.textContent.includes('信息核验专员') || document.body.textContent.includes('表格专员')));
    const library = await page.evaluateHandle(() => [...document.querySelectorAll('button.sb-panelrow')].find(node => node.textContent.includes('资料库')));
    await library.asElement().click();
    await new Promise(resolve => setTimeout(resolve, 250));
    check('library view opens', await page.evaluate(() => document.body.textContent.includes('资料库')));
    await page.click('#brand-home');
    await new Promise(resolve => setTimeout(resolve, 200));
    await page.type('#input', '请做一次简短离线自检，只回复收到。');
    await page.click('#send');
    await page.waitForFunction(() => document.body.textContent.includes('收到'), { timeout: 15000 });
    check('offline chat round trip works', true);
    await page.screenshot({ path: path.join(OUT, 'packaged-app.png'), fullPage: true });
    check('no browser errors', errors.length === 0, errors.join('\n'));
    fs.writeFileSync(path.join(OUT, 'report.json'), JSON.stringify({ base: BASE, results, errors }, null, 2));
    console.log(JSON.stringify({ pass: results.length, results, errors }, null, 2));
    await employeeHandle.dispose();
    await library.dispose();
  } finally { await browser.close(); }
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
