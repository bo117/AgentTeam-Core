const puppeteer = require(process.env.PUPPETEER_MODULE || 'D:/uitest/node_modules/puppeteer-core');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const BASE = process.env.WDA_BASE_URL || 'http://127.0.0.1:18890/';
const CHROME = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const OUT = path.resolve('D:/uitest/agentteam-public-download-test-' + Date.now());
const DOWNLOADS = path.join(OUT, 'downloads');
fs.mkdirSync(DOWNLOADS, { recursive: true });
const results = [];
const check = (name, pass, detail = '') => {
  results.push({ name, pass: Boolean(pass), detail });
  if (!pass) throw new Error(`${name}: ${detail}`);
};
const hash = file => {
  const value = crypto.createHash('sha256');
  value.update(fs.readFileSync(file));
  return value.digest('hex');
};

(async () => {
  const browser = await puppeteer.launch({
    executablePath: CHROME,
    headless: 'new',
    args: ['--no-first-run', '--disable-sync', '--disable-extensions'],
  });
  try {
    const context = await browser.createBrowserContext();
    const page = await context.newPage();
    const errors = [];
    const httpErrors = [];
    page.on('pageerror', error => errors.push(String(error)));
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
    page.on('response', response => { if (response.status() >= 400) httpErrors.push({ status: response.status(), url: response.url() }); });
    await page.setViewport({ width: 1440, height: 1000 });
    await page.goto(BASE, { waitUntil: 'networkidle0' });
    check('official homepage opens without login', await page.$eval('h1', node => node.textContent.includes('六个执行岗位')));
    check('three public download cards are visible', await page.$$eval('.download-list .download-card', nodes => nodes.length === 3));
    check('no access token input exists', await page.evaluate(() => !document.querySelector('input[type="password"]')));
    const release = await page.evaluate(async () => {
      const response = await fetch('release.json');
      return response.json();
    });
    check('release metadata is publicly readable', release.public_download === true && Object.keys(release.assets).length === 3);
    for (const key of ['windows', 'linux', 'source']) {
      check(`${key} checksum is displayed`, await page.$eval(`#${key}-sha`, node => /^[a-f0-9]{64}$/.test(node.textContent)));
    }

    const firstFaq = await page.$('.faq-section summary');
    await firstFaq.click();
    check('FAQ interaction works', await page.$eval('.faq-section details', node => node.open));
    await page.screenshot({ path: path.join(OUT, 'official-site-1440.png'), fullPage: true });

    await context.setDownloadBehavior({ policy: 'allow', downloadPath: DOWNLOADS });
    for (const key of ['windows', 'linux', 'source']) {
      const asset = release.assets[key];
      const file = path.join(DOWNLOADS, asset.archive);
      const partial = file + '.crdownload';
      const completed = new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          watcher.close();
          reject(new Error(`${key} download timeout`));
        }, 120000);
        const check = () => {
          if (fs.existsSync(file) && fs.statSync(file).size === asset.bytes) {
            clearTimeout(timer);
            watcher.close();
            resolve(file);
          }
        };
        const watcher = fs.watch(DOWNLOADS, check);
        check();
      });
      await page.click(`#${key}-download`);
      const downloaded = await completed;
      check(`${key} anonymous download completes`, fs.existsSync(downloaded) && fs.statSync(downloaded).size === asset.bytes,
        `${asset.archive} ${fs.existsSync(downloaded) ? fs.statSync(downloaded).size : 'missing'}`);
      check(`${key} downloaded SHA-256 matches`, hash(downloaded) === asset.sha256);
    }

    await page.setViewport({ width: 390, height: 844 });
    await page.goto(BASE, { waitUntil: 'networkidle0' });
    check('mobile layout has no horizontal overflow', await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 2));
    check('mobile keeps all download cards', await page.$$eval('.download-list .download-card', nodes => nodes.length === 3));
    await page.screenshot({ path: path.join(OUT, 'official-site-390.png'), fullPage: true });
    check('no HTTP errors or login redirects', httpErrors.length === 0, JSON.stringify(httpErrors));
    check('no browser errors', errors.length === 0, errors.join('\n'));

    fs.writeFileSync(path.join(OUT, 'report.json'), JSON.stringify({ base: BASE, results, errors, httpErrors, release }, null, 2));
    console.log(JSON.stringify({ pass: results.length, out: OUT, results, errors, httpErrors }, null, 2));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
