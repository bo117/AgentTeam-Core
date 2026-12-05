/*
 * 思考过程 · 前端部分自测（2026-10-13）
 *
 * 重点盯两件容易悄悄坏掉的事：
 *   1. 整个 <script> 能不能编译（语法错 = 整个界面瘫掉）
 *   2. 新加的 CSS 有没有写在 </style> 之后（浏览器会直接报语法错）
 *
 * >> 教训：今天在这上面卡了很久 <<
 * 我用 vm.Script 自己造了四套定位方法（括号计数 / 二分 / 补括号 / 删行），
 * 全都指向错误的行号 —— 因为它们都在**猜测**结构。
 * 正解是把它写成 .js 文件让 `node` require，
 * node 会直接报「文件:行号」和出错那行的字符。
 *
 * 跑法： node 脚本/思考过程自测.js
 */
const fs = require('fs');
const path = require('path');

const HTML = path.join(__dirname, '..', 'wda', 'web', 'index.html');
const SRC = fs.readFileSync(HTML, 'utf8');

let pass = 0, fail = 0;
const failed = [];
function check(name, ok, detail) {
  if (ok) { pass++; console.log('PASS ' + name); }
  else { fail++; failed.push(name); console.log('FAIL ' + name + (detail ? '\n     ' + detail : '')); }
}

// --------------------------------------------------------------- 1 脚本能编译
console.log('---- 脚本语法 ----');
const m = SRC.match(/<script>([\s\S]*?)<\/script>/);
check('能找到 <script>', !!m);
if (m) {
  const code = m[0].replace(/<\/?script>/g, '');
  let err = '';
  try { new (require('vm').Script)(code); } catch (e) { err = e.message; }
  // >> 这里原来只用 vm.Script，报错不给行号 <<
  // 换成本文件里真正 import 一次，让 node 报「文件:行号」。
  check('整段脚本语法正确', !err, err);

  // 用 write + require 拿准确位置（临时文件用完删掉）
  if (err) {
    const tmp = path.join(__dirname, '_probe.js');
    fs.writeFileSync(tmp, 'module.exports = function(){\n' + code + '\n};');
    const { execFileSync } = require('child_process');
    let out = '';
    try { execFileSync(process.execPath, ['-e', 'require(' + JSON.stringify(tmp) + ')'], { encoding: 'utf8' }); }
    catch (e) { out = (e.stderr || '') + (e.stdout || ''); }
    fs.unlinkSync(tmp);
    const line = out.match(/_probe\.js:(\d+)/);
    console.log('     准确位置：' + (line ? 'script 内第 ' + (parseInt(line[1], 10) - 1) + ' 行' : out.split('\n')[2]));
  }
}

// --------------------------------------------------------------- 2 CSS 位置
console.log('\n---- CSS 必须在 </style> 之前 ----');
const styleEnd = SRC.indexOf('</style>');
check('存在 </style>', styleEnd > 0);
// 锁语义不锁字面量：只找「.foo{」会把组合选择器 `.foo, .bar{` 误判成缺样式
// （.dp-ws 就是这么被误判的——它和 .dp-ws-list 写在一行里）。
// 正确做法：这个类名后面跟到本条声明结束，中间不能出现 '{'。
for (const cls of ['.dp-bar', '.dp-row', '.dp-secret', '.dp-ws', '.dp-ws-row', '.dp-ws-list', '.dp-ws-count']) {
  const i = SRC.indexOf(cls);
  const j = i < 0 ? -1 : SRC.indexOf('{', i);
  const k = i < 0 ? -1 : SRC.indexOf('}', i);
  const ok = i > 0 && i < styleEnd && j > i && (k < 0 || j < k);
  check(cls.padEnd(16) + ' 在 style 内', ok,
    ok ? '' : (i < 0 ? '完全没找到该类名' : (j > i && k >= 0 && j > k ? '只出现在选择器列表里，本条没定义' : '落在 </style> 之后')));
}
const scriptStart = SRC.indexOf('<script>');
check('<script> 在 </style> 之后', scriptStart > styleEnd);

// --------------------------------------------------------------- 3 关键代码在
console.log('\n---- 关键代码没被改坏 ----');
const codeOnly = SRC.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');

check('工作区勾选区存在', codeOnly.includes('const picked = new Set()'));
check('勾选会传给接口',
  codeOnly.includes('include_workspace: [...picked]'),
  '没把勾选的文件传给后端 = 勾了也没用');
check('工作区接口被调用',
  codeOnly.includes('/api/datapack/workspace'));
check('跳过的文件会显示出来（不能静默）',
  codeOnly.includes('r.warnings') && codeOnly.includes('没能带上'));
check('count 在使用前声明（TDZ）',
  (() => {
    const i = codeOnly.indexOf('const count = el(');
    const j = codeOnly.indexOf('count.textContent =');
    return i > 0 && j > 0 && i < j;
  })(), 'const 暂时性死区：语法检查过得去，点一下才 ReferenceError');
// >> 这两条一开始放错了文件 <<
// _TOOL_LABEL 和 MUTATING 在 wda/coding/engine.py 里（Python 侧），
// 前端 JS 里当然找不到。放错文件的断言会永远红，
// 而「永远红的测试」等于没有测试。
// 已移到 脚本/思考过程自测.py。

// --------------------------------------------------------------- 4 旧防护没破
console.log('\n---- 静默失效防护没被改坏 ----');
check('设置页没有占位话术', !codeOnly.includes('还在配置中'));
check('询问卡片没有 typeof 兜底', !codeOnly.includes('typeof renderAskCard'));
check('没有调用不存在的 showToast', !codeOnly.includes('showToast('));
check('没有调用不存在的 showConfirm', !codeOnly.includes('showConfirm('));
check('提示用的是真实存在的 dpToast', codeOnly.includes('function dpToast'));
check('确认框用的是真实存在的 dpConfirm', codeOnly.includes('function dpConfirm'));
check('dpToast 内部用的是 addSys（存在的）',
  /function dpToast\(text\)\s*\{\s*addSys\(/.test(codeOnly));

// ---------------------------------------------------------------
console.log('\n' + '='.repeat(62));
console.log(`结果：${pass}/${pass + fail} 通过`);
if (fail) { console.log('失败项：'); for (const n of failed) console.log('  - ' + n); }
console.log('='.repeat(62));
process.exit(fail ? 1 : 0);
