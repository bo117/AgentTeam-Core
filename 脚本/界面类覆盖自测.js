// 界面类覆盖自测 —— JS 产出的每个 class 都必须有 CSS 定义。
//
// >> 为什么要有这个测试 <<
// 2026-10-16 深夜发现 78 个类裸奔（模型面板 .mpop-row 全家、文档面板 dp-*、
// 设置 mset-*、插件 p-*……），起因是装配时「按类搬移旧样式」把组合选择器
// 误判成同名丢弃。最扎眼的表现：16×16 的 chevron svg 没有尺寸约束，
// 按浏览器默认 300×150 渲染成一个大黑箭头糊在模型面板正中。
// 「存在但用不上」是一类缺陷；「用上了但没穿衣服」是同一类的另一面。
//
// 用法：node 脚本/界面类覆盖自测.js

const fs = require('fs');
const path = require('path');
const SRC = path.join(__dirname, '..', 'wda', 'web', 'index.html');
const idx = fs.readFileSync(SRC, 'utf-8');

let fail = 0, total = 0;
const check = (name, ok, hint) => {
  total++;
  console.log((ok ? '  PASS  ' : '  FAIL  ') + name + (ok || !hint ? '' : '\n        ' + hint));
  if (!ok) fail++;
};

// ---- CSS 侧：定义过的类（先剥注释再扫，防止把文档里的「.css」当类）
const css = [...idx.matchAll(/<style\b[^>]*>([\s\S]*?)<\/style>/gi)]
  .map(([, content]) => content).join('\n').replace(/\/\*[\s\S]*?\*\//g, '');
const defined = new Set();
for (const m of css.matchAll(/\.([a-zA-Z][\w-]*)/g)) defined.add(m[1]);

// ---- JS 侧：引用的类（body 之后：innerHTML 模板串 / el() / classList）
const js = idx.slice(Math.max(0, idx.indexOf('<body')));
const used = new Set();
for (const m of js.matchAll(/class=\\?"([a-zA-Z][\w-]*(?:\s+[a-zA-Z][\w-]*)*)/g))
  for (const c of m[1].split(' ')) used.add(c);
for (const m of js.matchAll(/el\('(\w+)',\s*'([^']*)'/g))
  for (const c of m[2].split(' ')) if (/^[a-zA-Z][\w-]*$/.test(c)) used.add(c);
for (const m of js.matchAll(/classList\.(?:add|toggle|remove)\('([^']+)'/g))
  for (const c of m[1].split(' ')) used.add(c);

const missing = [...used].filter(c => !defined.has(c)).sort();

check('JS 引用的类都有 CSS 定义（0 裸奔）',
  missing.length === 0,
  '缺定义: ' + missing.join(' '));
check('类引用非空（抽取器没失效）', used.size > 250,
  '只抽到 ' + used.size + ' 个 —— 抽取正则或锚点漂了，先修测试');
check('body 侧切片正确（<body 锚点能找到）', idx.indexOf('<body') > 0);

// ---- 已知重点组件必须整装（防再次被「同名丢弃」误伤）
for (const cls of ['mpop-row', 'mpop-kv', 'dp-row', 'sk-card', 'prow', 'card', 'field']) {
  check('重点组件 .' + cls + ' 有定义', defined.has(cls));
}
// chevron 约束：模型面板的小箭头永远不许再长成 300px
check('.mpop-row .v svg 有尺寸约束', /\.mpop-row \.v svg\{[^}]*width:\s*12px/.test(css));

console.log('\n结果：' + (total - fail) + '/' + total + ' 通过');
process.exit(fail ? 1 : 0);
