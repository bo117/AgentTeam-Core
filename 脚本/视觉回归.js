const puppeteer = require('puppeteer-core');
const fs = require('fs');
const path = require('path');

const base = process.env.WDA_BASE_URL || 'http://127.0.0.1:8848/';
const out = path.resolve(__dirname, '..', 'dist', '视觉2验收');
fs.mkdirSync(out, { recursive: true });

(async () => {
  const browser = await puppeteer.launch({
    executablePath: process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe',
    headless: 'new',
    userDataDir: 'D:/uitest/chrome-visual2',
    args: ['--no-first-run', '--disable-sync', '--disable-extensions'],
  });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
    await page.setViewport({ width: 1440, height: 920 });
    await page.goto(base, { waitUntil: 'networkidle0' });
    await page.waitForSelector('#input');
    const onboarding = await page.$('#ob-go');
    if (onboarding) await onboarding.click();
    await new Promise(resolve => setTimeout(resolve, 250));
    await page.screenshot({ path: path.join(out, 'chat-1440.png'), fullPage: true });
    await page.evaluate(() => [...document.querySelectorAll('button.sb-panelrow')].find(node => node.textContent.includes('数字员工')).click());
    await page.waitForSelector('#emp-tab-catalog');
    await page.click('#emp-tab-catalog');
    await page.waitForFunction(() => document.querySelectorAll('#emp-catalog-results .stf-card').length === 36);
    await page.screenshot({ path: path.join(out, 'catalog-1440.png'), fullPage: true });
    await page.setViewport({ width: 760, height: 900 });
    await new Promise(resolve => setTimeout(resolve, 250));
    await page.screenshot({ path: path.join(out, 'catalog-760.png'), fullPage: true });
    const metrics = await page.evaluate(() => ({
      width: window.innerWidth,
      scrollWidth: document.documentElement.scrollWidth,
      sidebarBackground: getComputedStyle(document.querySelector('.sb-root')).backgroundColor,
      cardRadius: getComputedStyle(document.querySelector('.stf-card')).borderRadius,
    }));
    console.log(JSON.stringify({ errors, metrics }, null, 2));
    if (errors.length) process.exitCode = 1;
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
