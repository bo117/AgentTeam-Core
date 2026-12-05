const puppeteer = require('puppeteer-core');
const fs = require('fs');
const path = require('path');

const out = path.resolve(__dirname, '..', 'dist', '全站按钮审计');
fs.mkdirSync(out, { recursive: true });
const views = ['market', 'employees', 'chat', 'code', 'plugins', 'tools', 'mcp', 'library', 'schedule', 'profile', 'wechat', 'privacy', 'forum', 'settings'];
const dangerous = /清空|卸载|安装|装上|发送|确认|授权|连接|测试|运行|执行|开始|提交|导出|导入|获取|申请|扫码|绑定|断开|重试|重启|更新|下载|发送邮件/i;
const report = { tested: [], skipped: [], failures: [], dialogs: [], errors: [] };
let pageErrors = [];

function labelOf(node) {
  return (node.innerText || node.textContent || node.title || node.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ').slice(0, 120);
}

(async () => {
  const browser = await puppeteer.launch({
    executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
    headless: 'new',
    userDataDir: 'D:/uitest/chrome-full-button-audit',
    args: ['--no-first-run', '--disable-sync', '--disable-extensions'],
  });
  try {
    const page = await browser.newPage();
    page.on('pageerror', error => pageErrors.push(String(error)));
    page.on('console', message => { if (message.type() === 'error') pageErrors.push(message.text()); });
    page.on('dialog', async dialog => {
      report.dialogs.push({ type: dialog.type(), message: dialog.message() });
      await dialog.dismiss().catch(() => {});
    });
    await page.setViewport({ width: 1440, height: 920 });
    await page.goto(process.env.WDA_BASE_URL || 'http://127.0.0.1:8848/', { waitUntil: 'networkidle0' });
    await page.waitForSelector('#input');
    if (await page.$('#ob-go')) await page.click('#ob-go');
    await new Promise(resolve => setTimeout(resolve, 200));

    for (const view of views) {
      await page.evaluate(id => [...document.querySelectorAll('button.sb-panelrow')].find(node => node.dataset.view === id)?.click(), view);
      await new Promise(resolve => setTimeout(resolve, 350));
      const buttons = await page.evaluate(() => {
        const visible = node => {
          const style = getComputedStyle(node);
          const rect = node.getBoundingClientRect();
          return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
        };
        return [...document.querySelectorAll('button')].filter(visible).map((node, index) => ({
          index,
          id: node.id,
          text: (node.innerText || node.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 120),
          title: node.title || '',
          aria: node.getAttribute('aria-label') || '',
          cls: node.className || '',
          disabled: Boolean(node.disabled),
          inModal: Boolean(node.closest('.modal-mask')),
          inSidebar: Boolean(node.closest('.sidebarCol')),
        }));
      });
      for (const button of buttons) {
        const label = button.text || button.title || button.aria || button.id || `button-${button.index}`;
        const reason = button.disabled ? 'disabled'
          : button.inSidebar ? 'sidebar-navigation'
          : dangerous.test(label) ? 'destructive-or-external'
          : !label ? 'no-label'
          : '';
        if (reason) {
          report.skipped.push({ view, label, reason });
          continue;
        }
        const beforeErrors = pageErrors.length;
        try {
          await page.evaluate(index => {
            const nodes = [...document.querySelectorAll('button')].filter(node => {
              const style = getComputedStyle(node);
              const rect = node.getBoundingClientRect();
              return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
            });
            nodes[index]?.click();
          }, button.index);
          await new Promise(resolve => setTimeout(resolve, 120));
          const modalOpen = await page.$('.modal-mask.open');
          if (modalOpen) {
            const closed = await page.evaluate(() => {
              const modal = document.querySelector('.modal-mask.open');
              const close = modal?.querySelector('.modal-head .x, .modal-close, [data-close]');
              if (close) { close.click(); return true; }
              return false;
            });
            if (!closed) await page.keyboard.press('Escape');
            await new Promise(resolve => setTimeout(resolve, 80));
          }
          const currentView = await page.evaluate(() => window.__view || 'chat');
          if (currentView !== view) {
            await page.evaluate(id => [...document.querySelectorAll('button.sb-panelrow')].find(node => node.dataset.view === id)?.click(), view);
            await new Promise(resolve => setTimeout(resolve, 180));
          }
          if (pageErrors.length > beforeErrors) {
            report.failures.push({ view, label, error: pageErrors.slice(beforeErrors).join(' | ') });
          } else {
            report.tested.push({ view, label });
          }
        } catch (error) {
          report.failures.push({ view, label, error: String(error) });
        }
      }
    }
    report.errors = pageErrors;
    fs.writeFileSync(path.join(out, 'report.json'), JSON.stringify(report, null, 2));
    console.log(JSON.stringify({ tested: report.tested.length, skipped: report.skipped.length, failures: report.failures.length, dialogs: report.dialogs.length, errors: report.errors.length }, null, 2));
    if (report.failures.length) console.log(JSON.stringify(report.failures.slice(0, 30), null, 2));
    if (report.failures.length || report.errors.length) process.exitCode = 1;
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
