/*
 * 界面观感自测 —— 盯住 2026-10-13 那批「让它看起来不难受」的改动
 * （2026-10-16 DSH 布局改版后按新规格重写断言：右上角 gauge → 侧栏
 *   sb-ctxmeter、提示行 → ib-under、空态 hero 对齐上游 HeroShell。）
 *
 * 为什么要有这个
 * --------------
 * 界面改动**没有功能测试能覆盖**。`面板渲染自测.js` 测的是
 * 「面板渲染不抛异常」，而「有没有标签、条是不是太宽」它一律不管。
 *
 * 后果很具体：某天有人「顺手清理一下 CSS」，
 * 把 `.gauge-name` 删了，右上角又变回那条没头没尾的灰杠，
 * **所有测试照样全绿**。
 *
 * 所以这里只盯一件事：**那些「难受」的点有没有被改回来**。
 *
 * >> 踩坑：文件第一版用了 Python 的 """docstring""" <<
 * JS 不认，报 SyntaxError 指向第 3 行 —— 一个看起来完全无辜的行号。
 *
 * 跑法： node 脚本/界面观感自测.js
 */

const fs = require('fs');
const path = require('path');

const HTML = path.join(__dirname, '..', 'wda', 'web', 'index.html');
const SRC = fs.readFileSync(HTML, 'utf8');

let pass = 0, fail = 0;
const failedNames = [];
function check(name, ok, detail) {
  if (ok) { pass++; console.log('PASS ' + name); }
  else {
    fail++; failedNames.push(name);
    console.log('FAIL ' + name + (detail ? '\n     ' + detail : ''));
  }
}

// ===========================================================================
// 2026-10-16 DSH 布局改版：右上角 gauge 整个移除，上下文仪表改为
// 侧栏底部的 sb-ctxmeter（上游 ContextMeter 规格）。断言跟着新规格走。
console.log('---- 上下文仪表不能变回没头没尾的灰杠（DSH ctxmeter）----');
check('仪表是独立组件（sb-ctxmeter）',
  /class="sb-ctxmeter"/.test(SRC) && /\.sb-ctxmeter\{/.test(SRC),
  '退回成孤零零百分比 = 没加载完的观感');
check('文案带历史条数（不是光秃秃的百分比）',
  /历史 ' \+ \(cx\.messages \|\| 0\)/.test(SRC),
  'renderSide 必须把 历史 n 条 一起写进 gauge-txt');
check('条是 4px 短条（文字主导，不像加载条）',
  /\.sb-ctxmeter \.bar\{[^}]*height:\s*4px/.test(SRC));
check('接近上限会变色（warn / crit 两档）',
  /\.sb-ctxmeter\.warn \.fill/.test(SRC) && /\.sb-ctxmeter\.crit \.fill/.test(SRC));
check('悬停有说明（title 里有「上下文」）',
  /title="上下文占用[^"]*"/.test(SRC));

// ===========================================================================
// 2026-10-16：提示行改为输入卡片正下方的 .ib-under（上游 InputBar 规格，
// 12px + quaternary 是上游原值 —— 比旧版的「加粗描边」更克制）。
console.log('\n---- 输入框下方的提示行 ----');
check('提示行有 kbd 样式（全局 kbd 规则）', /(^|\n)kbd\{/.test(SRC));
check('Enter 用 <kbd> 包起来了', /<kbd>Enter<\/kbd>/.test(SRC));
check('Shift + Enter 用 <kbd> 包起来了', /<kbd>Shift<\/kbd>\s*\+\s*<kbd>Enter<\/kbd>/.test(SRC));
check('提示行挂在输入卡片正下方（ib-under）', /\.ib-under\{/.test(SRC),
  '脱离输入卡片的提示行会飘回页面底部');
check('提示行是 12px（上游 InputBar hint 原值）',
  /\.ib-under\{[^}]*font-size:\s*12px/.test(SRC));
check('提示行用 quaternary 弱化（上游原值）',
  /\.ib-under\{[^}]*color:\s*var\(--xb-alias-label-quaternary\)/.test(SRC));

// ===========================================================================
console.log('\n---- 空状态要有视觉重心 ----');
// 原问题：图标 opacity .2 几乎看不见，标题只 16px，
//         整块飘在空白里，视线没落点。
check('图标不再是 opacity .2', !/\.empty-chat svg\{[^}]*opacity:\s*\.2/.test(SRC),
  '.2 = 基本看不见，视觉重心不成立');
check('图标有明确尺寸（svg 不给宽高会按 300x150 渲染）',
  /\.empty-chat svg\{[^}]*width:\s*30px/.test(SRC));
check('空状态标题字号够大（>=18px，DSH hero 为 26px）',
  (() => {
    const m = SRC.match(/\.empty-chat h3\{[^}]*font-size:\s*(\d+(?:\.\d+)?)px/);
    return m && parseFloat(m[1]) >= 18;
  })(), '原来只有 16px，在大片空白里撑不住');
check('示例按钮有 hover 反馈',
  /\.empty-chat \.chips span:hover\{[^}]*background/.test(SRC),
  '胶囊没有 hover 态，六个散在空白里像死的');
check('示例区限宽到输入卡片同款（视觉重心居中）',
  /\.empty-chat > div\{[^}]*max-width:\s*var\(--xb-composer-card-max-width\)/.test(SRC));

// ===========================================================================
console.log('\n---- 右栏卡片：报错要独立成条，步骤要折叠 ----');
// 原问题：4 步说明 + 一整段红色报错平铺，权重一样，糊成一片。
check('报错有独立样式类', /\.ch-hint\{/.test(SRC));
check('报错有底色（能一眼扫到）',
  /\.ch-hint\{[^}]*background:\s*var\(--xb-alias-state-warn-tertiary\)/.test(SRC),
  '报错条得有状态底色（DSH warn-tertiary）');
check('报错有左边框（层级锚点）',
  /\.ch-hint\{[^}]*border-left:\s*2px/.test(SRC));
check('长报错不会撑爆卡片', /\.ch-hint\{[^}]*overflow-wrap:\s*anywhere/.test(SRC));
// >> 这里断言写错过一次 <<
// 第一版查 `class="ch-steps"` 字面量，但代码里是用
// el('details', 'ch-steps') 动态创建的 —— 标签和类名分开写。
// 断言要么查 innerHTML，要么查 el() 调用，两个不能混。
check('步骤用 <details> 折叠',
  /\.ch-steps\{/.test(SRC) && /el\('details',\s*'ch-steps'\)/.test(SRC),
  '找不到 el(\'details\', \'ch-steps\') —— 步骤又变回平铺了');
check('折叠区不是直接平铺 <ol>',
  !/ccard\.innerHTML[\s\S]{0,400}\+ '<ol>/.test(SRC),
  '还平铺着 ol 说明没改成折叠，只是加了个样式类');
check('折叠三角图标被换掉（用线性 +/-）',
  /\.ch-steps summary::before\{[^}]*content:\s*["'](\+|＋)/.test(SRC));
check('展开态有不同标记',
  /\.ch-steps\[open\] summary::before\{[^}]*content:\s*["'](−|－|--)/.test(SRC));

// ===========================================================================
console.log('\n---- 位置正确性（记忆里踩过的坑） ----');
// 「CSS 写进了 <script> 里」—— 浏览器会直接报语法错。
const styleBlocks = [...SRC.matchAll(/<style\b[^>]*>([\s\S]*?)<\/style>/gi)];
const inlineStyle = styleBlocks.map(([, text]) => text).join('\n');
const styleEnd = styleBlocks.reduce((last, m) => Math.max(last, m.index + m[0].length), -1);
const scriptStart = SRC.search(/<script\b/i);
check('存在 CSS 样式块', styleBlocks.length > 0);
check('存在 <script>', scriptStart > 0);
for (const [cls, cssSel] of [
  ['sb-ctxmeter', /^\.sb-ctxmeter\{/m],
  ['ch-hint', /^\.ch-hint\{/m],
  ['ch-steps', /^\.ch-steps\{/m],
  ['ib-under', /^\.ib-under\{/m],
]) {
  check(`${cls} 的 CSS 在样式块内`, cssSel.test(inlineStyle), '未在任何样式块内找到对应选择器');
}
check('<script> 在 </style> 之后', scriptStart > styleEnd);

// ===========================================================================
console.log('\n---- 静默失效防护没被改坏 ----');
check('设置页没有占位话术', !/还在配置中/.test(
  SRC.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '')),
  '注释里可以提，代码里不能有 —— 否则又变成「把 bug 伪装成功能」');
check('询问卡片没有 typeof 兜底',
  !/typeof renderAskCard/.test(
    SRC.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '')));

// ===========================================================================
console.log('\n' + '='.repeat(62));
console.log(`结果：${pass}/${pass + fail} 通过`);
if (fail) {
  console.log('失败项：');
  for (const n of failedNames) console.log('  - ' + n);
}
console.log('='.repeat(62));
process.exit(fail ? 1 : 0);