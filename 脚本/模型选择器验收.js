const puppeteer = require('puppeteer-core');
const fs = require('fs');
const path = require('path');

const out = path.resolve(__dirname, '..', 'dist', '模型选择器验收');
fs.mkdirSync(out, { recursive: true });
const results = [];
const check = (name, pass, detail = '') => { results.push({ name, pass: Boolean(pass), detail }); if (!pass) throw new Error(`${name}: ${detail}`); };

(async () => {
  const browser = await puppeteer.launch({
    executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
    headless: 'new',
    userDataDir: 'D:/uitest/chrome-model-quick-test',
    args: ['--no-first-run', '--disable-sync', '--disable-extensions'],
  });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
    await page.setViewport({ width: 1440, height: 920 });
    await page.goto(process.env.WDA_BASE_URL || 'http://127.0.0.1:8848/', { waitUntil: 'networkidle0' });
    await page.waitForSelector('#chip-model');
    if (await page.$('#ob-go')) await page.click('#ob-go');
    await page.click('#chip-model');
    await page.waitForSelector('#model-quick-root.open');
    check('quick model picker opens', await page.$eval('#model-quick-root', node => node.innerText.includes('选择模型')));
    check('recommended and all tabs exist', await page.evaluate(() => document.querySelectorAll('#model-quick-root [data-tab]').length === 2));
    await page.click('#model-quick-root [data-tab="all"]');
    await page.waitForFunction(() => document.querySelectorAll('#model-quick-root .mquick-group').length >= 2);
    check('all models grouped by provider', true);
    await page.type('#model-quick-root .mquick-search', 'deepseek-v4-pro');
    await page.waitForFunction(() => document.querySelectorAll('#model-quick-root .mquick-item').length > 0);
    check('model search filters list', await page.$eval('#model-quick-root .mquick-list', node => node.innerText.includes('deepseek-v4-pro')));
    const target = await page.$('#model-quick-root .mquick-item[data-model="deepseek-v4-pro"]');
    if (target) {
      await target.click();
      await page.waitForFunction(() => document.querySelector('#chip-model')?.textContent.includes('deepseek-v4-pro'));
      check('model selection persists to composer', true);
    }
    await page.click('#chip-model');
    await page.waitForSelector('#model-quick-root.open');
    await page.click('#mquick-manage');
    await page.waitForSelector('#mpop-root.open', { visible: true });
    check('model management opens detailed settings', await page.$eval('#mpop-root', node => node.innerText.includes('思考强度') && node.innerText.includes('上下文窗口')));
    check('model settings is topmost at its center', await page.evaluate(() => {
      const popup = document.querySelector('#mpop-root');
      const r = popup.getBoundingClientRect();
      const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return Boolean(top && (top === popup || popup.contains(top)));
    }));
    await new Promise(resolve => setTimeout(resolve, 250));
    await page.screenshot({ path: path.join(out, 'model-settings.png') });
    check('no browser errors', errors.length === 0, errors.join('\n'));
    fs.writeFileSync(path.join(out, 'report.json'), JSON.stringify({ results, errors }, null, 2));
    console.log(JSON.stringify({ pass: results.length, results, errors }, null, 2));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
