const puppeteer = require('puppeteer-core');
const fs = require('fs');
const path = require('path');

const out = path.resolve(__dirname, '..', 'dist', '界面重建验收');
fs.mkdirSync(out, { recursive: true });
const results = [];
const check = (name, pass, detail = '') => { results.push({ name, pass: Boolean(pass), detail }); if (!pass) throw new Error(`${name}: ${detail}`); };

(async () => {
  const browser = await puppeteer.launch({
    executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
    headless: 'new',
    userDataDir: 'D:/uitest/chrome-ui-rebuild-test',
    args: ['--no-first-run', '--disable-sync', '--disable-extensions'],
  });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
    await page.setViewport({ width: 1440, height: 920 });
    await page.goto(process.env.WDA_BASE_URL || 'http://127.0.0.1:8848/', { waitUntil: 'networkidle0' });
    await page.waitForSelector('#input');
    if (await page.$('#ob-go')) await page.click('#ob-go');
    await new Promise(resolve => setTimeout(resolve, 200));

    await page.evaluate(() => [...document.querySelectorAll('button.sb-panelrow')].find(node => node.textContent.includes('聊天室')).click());
    await page.waitForSelector('.forum-shell');
    check('forum workspace renders', await page.$eval('.forum-workspace', node => getComputedStyle(node).gridTemplateColumns.split(' ').length === 2));
    await page.screenshot({ path: path.join(out, 'forum-1440.png'), fullPage: true });
    await page.click('#forum-new-room');
    await page.waitForSelector('#forum-composer.open', { visible: true });
    check('forum composer opens', await page.$eval('#fm-topic', node => Boolean(node)));
    await page.type('#fm-topic', '测试讨论：如何统一团队交付质量');
    await page.screenshot({ path: path.join(out, 'forum-composer-1440.png') });
    await page.click('#forum-composer .modal-head .x');
    await page.waitForSelector('#forum-composer', { hidden: true });

    await page.evaluate(() => [...document.querySelectorAll('button.sb-panelrow')].find(node => node.textContent.includes('设置')).click());
    await page.waitForSelector('#v-page.on');
    await new Promise(resolve => setTimeout(resolve, 300));
    const theme = await page.evaluate(() => ({
      body: getComputedStyle(document.body).backgroundColor,
      page: getComputedStyle(document.querySelector('#v-page')).backgroundColor,
      card: getComputedStyle(document.querySelector('.set-card') || document.body).backgroundColor,
      text: getComputedStyle(document.body).color,
    }));
    check('settings uses light surface', theme.body === 'rgb(245, 247, 250)' && theme.card === 'rgb(255, 255, 255)', JSON.stringify(theme));
    await page.screenshot({ path: path.join(out, 'settings-1440.png'), fullPage: true });

    const views = ['market', 'employees', 'chat', 'code', 'plugins', 'tools', 'mcp', 'library', 'schedule', 'profile', 'wechat', 'privacy', 'forum'];
    const viewColors = [];
    for (const view of views) {
      await page.evaluate(id => [...document.querySelectorAll('button.sb-panelrow')].find(node => node.dataset.view === id)?.click(), view);
      await new Promise(resolve => setTimeout(resolve, 180));
      viewColors.push(await page.evaluate(id => {
        const main = document.querySelector('#v-page.on') || document.querySelector('#v-chat.on') || document.body;
        return { id, background: getComputedStyle(main).backgroundColor, text: getComputedStyle(main).color };
      }, view));
    }
    check('all main views use light backgrounds', viewColors.every(item => ['rgb(255, 255, 255)', 'rgb(245, 247, 250)', 'rgb(248, 250, 252)', 'rgba(0, 0, 0, 0)'].includes(item.background)), JSON.stringify(viewColors));
    check('no browser errors', errors.length === 0, errors.join('\n'));
    fs.writeFileSync(path.join(out, 'report.json'), JSON.stringify({ results, errors, theme, viewColors }, null, 2));
    console.log(JSON.stringify({ pass: results.length, results, errors, theme, viewColors }, null, 2));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
