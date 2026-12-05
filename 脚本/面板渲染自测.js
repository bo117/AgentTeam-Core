#!/usr/bin/env node
/* 面板渲染自测 —— 补上「点了没反应」的缺口。
 *
 * 背景：原来的 界面接线自测.js 只测「发消息」一条链，
 * 面板渲染完全没测过 —— 所以 panelMcp 之类抛异常也没人发现。
 *
 * 它做什么：把 index.html 里的 RENDER-CORE 抽出来，在假 DOM 上真跑一遍，
 * 每个面板都调一次，看是抛异常、还是产出了内容。
 * 「没内容」和「有内容但空」是两回事，前者是坏了。
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const HTML = path.join(__dirname, '..', 'wda', 'web', 'index.html');
const src = fs.readFileSync(HTML, 'utf8');

let pass = 0, fail = 0;
const fails = [];
function check(name, ok, detail) {
  if (ok) { pass++; console.log('PASS ' + name); }
  else { fail++; fails.push(name + (detail ? '  ← ' + detail : '')); console.log('FAIL ' + name + (detail ? '  ← ' + detail : '')); }
}

// ---------------------------------------------------------------- 假 DOM
function mkEl(tag) {
  const e = {
    tagName: (tag || 'div').toUpperCase(),
    _kids: [], _cls: new Set(), _html: '', _text: '',
    style: new Proxy({}, {
      get(t, p) {
        // 布局内核走 style.setProperty('--xb-frame-*', …) —— 代理要认它
        if (p === 'setProperty') return (n, v) => { t[n] = v; };
        return t[p] !== undefined ? t[p] : '';
      },
      set(t, p, v) { t[p] = v; return true; },
    }),
    dataset: {},
    classList: {
      add(c) { e._cls.add(c); }, remove(c) { e._cls.delete(c); },
      toggle(c, on) { if (on === undefined) { e._cls.has(c) ? e._cls.delete(c) : e._cls.add(c); } else { on ? e._cls.add(c) : e._cls.delete(c); } return e._cls.has(c); },
      contains(c) { return e._cls.has(c); },
    },
    get className() { return [...e._cls].join(' '); },
    set className(v) { e._cls = new Set(String(v || '').split(/\s+/).filter(Boolean)); },
    appendChild(c) { e._kids.push(c); return c; },
    append(...cs) { cs.forEach(c => e._kids.push(c)); },
    removeChild(c) { const i = e._kids.indexOf(c); if (i >= 0) e._kids.splice(i, 1); },
    replaceChildren(...cs) { e._kids = cs; },
    remove() {},
    // 布局内核（AppFrame）会用到的元素能力 —— 缺了就是沙箱不全，不是页面坏
    toggleAttribute() {}, setAttribute() {}, getAttribute() { return null; },
    removeAttribute() {},
    get clientWidth() { return 1200; },
    scrollTo() {},
    set innerHTML(v) { e._html = String(v); if (v === '') e._kids = []; },
    get innerHTML() { return e._html; },
    set textContent(v) { e._text = String(v); },
    get textContent() { return e._text; },
    get outerHTML() {
      const kids = e._kids.map(k => (k && k.outerHTML) || '').join('');
      return '<' + e.tagName.toLowerCase() + ' class="' + e.className + '">' + e._html + kids + '</' + e.tagName.toLowerCase() + '>';
    },
    // 递归找内容 —— 用来看面板有没有真的产出东西
    _allText() {
      let s = e._html + ' ' + e._text;
      e._kids.forEach(k => { s += ' ' + (k._allText ? k._allText() : ''); });
      return s;
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    addEventListener() {},
    onclick: null, onchange: null, oninput: null, onsubmit: null,
  };
  return e;
}

const els = {};
function byId(id) { return els[id] || (els[id] = mkEl('div')); }

const sandbox = {
  console: { log() {}, error() {}, warn() {}, info() {} },
  setTimeout, clearTimeout, setInterval, clearInterval,
  document: {
    getElementById: byId,
    querySelector() { return mkEl('div'); },
    querySelectorAll() { return []; },
    createElement: mkEl,
    body: mkEl('body'),
    addEventListener() {},
    documentElement: mkEl('html'),
  },
  window: { __view: 'chat', location: { protocol: 'http:' }, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) },
  location: { protocol: 'http:', href: 'http://127.0.0.1:8848/' },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }),
  navigator: { clipboard: { writeText: () => Promise.resolve() }, userAgent: 'node' },
  history: { replaceState() {} },
  el: mkEl, esc: (s) => String(s == null ? '' : s),
  _pad: (s) => String(s),
  alert() {}, confirm: () => false, prompt: () => '',
  Request: class {}, URL: class {}, AbortController: class { constructor() { this.signal = {}; } abort() {} },
  // ↓ index.html 里那些真实的全局工具函数，抽出来的面板要用它们。
  // 漏一个就是 "X is not defined" —— 那是测试沙箱不全，不是页面坏。
  $: id => byId(id),
  // 页面顶部那批 DOM 引用（第 844 行附近一次性取的）。
  // 缺一个就报 "X is not defined" —— **一次性补齐，别一个一个试**，
  // 我补到第四个才反应过来该看源码把它们全列出来。
  detail: byId('detail'), dTitle: byId('d-title'), dBody: byId('d-body'),
  topbar: byId('topbar'), gauge: byId('gauge'), gaugeFill: byId('gauge-fill'),
  gaugeTxt: byId('gauge-txt'), controlEl: byId('control'),
  nav: byId('nav'), lists: byId('lists'), main: byId('main'),
  ver: byId('ver'), input: byId('input'), skq: byId('sk-q'),
  el: (t, c, txt) => { const e = mkEl(t); if (c) e.className = c; if (txt != null) e.textContent = txt; return e; },
  field: (label, value, type) => {
    const w = mkEl('div'); w.className = 'fld';
    w.appendChild(mkEl('label')).textContent = label;
    const i = mkEl('input'); i.value = value; i.type = type || 'text';
    w.appendChild(i);
    w._input = i; return w;
  },
  note: (html) => { const e = mkEl('div'); e.className = 'note'; e.innerHTML = html; return e; },
  ico: (name) => `<svg viewBox="0 0 16 16"></svg>`,
  sec: (t) => { const e = mkEl('div'); e.className = 'mk-bar'; e.innerHTML = `<b>${t}</b>`; return e; },
  btn: (label, fn) => { const e = mkEl('button'); e.textContent = label; e.onclick = fn; return e; },
  isBtn: () => false,
};
sandbox.globalThis = sandbox;
sandbox.self = sandbox;
vm.createContext(sandbox);

// ---------------------------------------------------------------- 抽代码
// 只抽 RENDER-CORE 里定义的那批纯渲染函数 —— 整份index.html 依赖太多，
// 全量加载会把 fetch/DOM 假设全带进来。
// **要认两种写法**：``function name()`` 和 ``const name = (…) =>``。
//   第二版加箭头函数支持是因为 renderSide 是箭头函数 —��
//   只认 function 的话它压根抽不出来，那条测试就永远测不到东西，
//   看起来「测了」，其实是个空壳。
//>> 这里踩了两个坑<<
 //  1. 这个文件是 **CRLF 行尾**，所以用 ``^\\s*`` 定位函数会失效 ——
 //     `^` 匹配行首时后面是 `\r`，`\s*` 能吃掉它，但函数名前的缩进里
 //     混进 `\r` 就跟正则对不上了。改成按行匹配、剥掉 `\r` 再拼。
 //  2. 从函数头找第一个 ``{`` 会抓到**参数括号**里去
 //     （比如 ``renderSide(st) {`` 的 ``(`` 不是 ``{``，但箭头函数
 //     ``const f = (a) => {`` 就容易看错）。改成数括号配对。
 
// 抽出「函数体」：把 ``function NAME(args) {`` 的头去掉，返回 ``{...}``。
// 用来做 (function NAME(){...}) 包装，不用在函数体末尾追加任何东西。
function extractBody(names, fname) {
  const code = extract(names);
  if (!code) return 'function f() {\n}';
  const m = code.match(/^(\s*)(async\s+)?function\s+[A-Za-z_$][\w$]*\s*(\([^)]*\))\s*\{/);
  if (!m) return code;
  // 输出完整的函数定义：``[async ]function NAME(params) { ... }``
  // 少了 function 关键字会变成裸函数表达式 → 语法错，
  // 而报错指向那个看起来完全正常的函数名，**非常误导**。
  return (m[2] ? 'async ' : '') + 'function ' + (fname || 'f') + m[3] + ' '
    + code.slice(m[0].indexOf('{'));
}

function extract(names) {
  const lines = src.split(/\r?\n/);
  const out = [];
  for (const n of names) {
    let start = -1, inline = null;
    for (let i = 0; i < lines.length; i++) {
      const L = lines[i];
      if (/^\s*(?:async\s+)?function\s+/.test(L)
          && new RegExp('^\\s*(?:async\\s+)?function\\s+' + n + '\\s*\\(').test(L)) {
        // >> 这里踩了一个隐蔽的坑 <<
        // 单行函数（``function f() { return 1; }``）括号在同一行内配平。
        // 原来「逐行数{}、归零就停」会把它当**空壳**截断 → 抽出来半截，
        // 后半段变成顶层代码，报 ``a is not defined``，
        // 而**页面本身完全正常**。排查方向被带偏了很久。
        const ob = L.indexOf('{'), cb = L.lastIndexOf('}');
        if (ob >= 0 && cb > ob) inline = L.trim();
        else start = i;
        break;
      }
      if (/^\s*(?:const|let|var)\s+/.test(L)
          && new RegExp('^\\s*(?:const|let|var)\\s+' + n + '\\s*=').test(L)) {
        start = i; break;
      }
    }
    if (inline) { out.push(inline); continue; }
    if (start < 0) continue;
    // 从这一行开始数 { } 配对，直到闭合
    let depth = 0, began = false, end = start;
    for (let i = start; i < lines.length; i++) {
      for (const ch of lines[i]) {
        if (ch === '{') { depth++; began = true; }
        else if (ch === '}') { depth--; }
      }
      if (began && depth <= 0) { end = i; break; }
      end = i;
    }
    out.push(lines.slice(start, end + 1).join('\n'));
  }
  return out.join('\n\n');
}

const PANELS = ['panelMcp', 'panelCatalog', 'panelSkills', 'panelLibrary',
                'panelSchedules', 'panelProfile', 'panelCode', 'panelWechat'];

const found = [];
const missing = [];
for (const p of PANELS) {
  (new RegExp('function\\s+' + p + '\\s*\\(').test(src) ? found : missing).push(p);
}
check('所有面板函数都存在于 index.html', missing.length === 0, missing.join(','));

// （core 在下面 allFns 收集完之后统一抽取）
sandbox.PANEL = null;
sandbox.VIEWS = [
  { id: 'chat', label: '对话' }, { id: 'market', label: '技能市场' },
  { id: 'tools', label: '工具' }, { id: 'mcp', label: 'MCP 接入' },
  { id: 'library', label: '资料库' }, { id: 'schedule', label: '定时任务' },
  { id: 'profile', label: '档案' }, { id: 'settings', label: '设置' },
];
sandbox.PANEL_OF = { tools: 'catalog', mcp: 'mcp', library: 'library',
                     schedule: 'schedules', profile: 'profile', skills: 'skills' };
sandbox.PAGE_GROUPS = {}; sandbox.PAGE_LEAD = {};
// renderSide 靠 UID 区分多用户，沙箱里没有 —— 补一个。
sandbox.UID = 'local-test';
// hint 是页面里「一次性提示条」的构造函数。它是**箭头函数常量**，
// 抽取器抓不到（会抓到同名局部变量），所以在沙箱里直接给一个等价的。
sandbox.hint = (html, ms) => {
  const d = mkEl('div');
  d.className = 'note';
  d.innerHTML = html || '';
  return d;
};
sandbox.ICO = {}; sandbox.ST = { mcp: {}, catalog: {} };
// DB 是页面里的 Proxy：把 appendChild/innerHTML 转发到「当前渲染目标」。
// 目标 = window.__panelTarget，没有就退回抽屉 d-body。
// 漏了它所有面板都会报 "DB.appendChild is not a function"。
const drawer = mkEl('div');
sandbox.DB = new Proxy({}, {
  get(_t, prop) {
    const target = sandbox.window.__panelTarget || drawer;
    const v = target[prop];
    return typeof v === 'function' ? v.bind(target) : v;
  },
  set(_t, prop, value) {
    const target = sandbox.window.__panelTarget || drawer;
    target[prop] = value;
    return true;
  },
});

console.log('\n---- 页面级语法（权威判据）----');
{
  const i = src.lastIndexOf('<script>'), j = src.lastIndexOf('</script>');
  const body = src.slice(i + 8, j);
  const vmMod = require('vm');
  try {
    new vmMod.Script(body);
    check('整个 script 语法正确', true);
  } catch (e) {
    check('整个 script 语法正确', false, String(e && e.message || e).slice(0, 140));
  }
  // 裸 CSS 混进 script 是本轮真实踩过的坑（.ask-card{...} 写在了 <script> 里）
  const bareCss = body.match(/^\s*(@media[^{]*|\.[a-zA-Z][\w-]*)\s*\{/m);
  check('script 里没有裸 CSS 规则', !bareCss,
    bareCss ? '发现 ' + bareCss[0].trim().slice(0, 30) + ' —— CSS 必须写在 <style> 里' : '');
  // 关键函数必须存在 —— 「调用不存在的函数」是这轮抓到的真 bug
  const defined = new Set();
  let m2;
  const r1 = /^\s*(?:async\s+)?function\s+([A-Za-z_$][\w$]*)/gm;
  while ((m2 = r1.exec(body)) !== null) defined.add(m2[1]);
  const r2 = /^\s*(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=/gm;
  while ((m2 = r2.exec(body)) !== null) defined.add(m2[1]);
  for (const n of ['renderAskCard', 'note', 'el', 'esc', 'DB', 'UID']) {
    check('已定义 ' + n, defined.has(n));
  }
}

// RENDER-CORE 加载失败时降级：只跑页面级静态检查。
// 声明必须在 try **外面**（否则下面的 if 访问不到 —— TDZ）。
let coreLoadFailed = false;

try {
  // 把文件里**所有**顶层 function 都抽出来导进沙箱。
  // >> 踩坑记录<<
  // 1. 原来只抽「想测的那几个」，结果 renderSide 依赖 group → hint → …
  //    一个一个补，补到第三个就发现这是无底洞。**全量抽取后不用补了**，
  //    而且以后新加函数自动被覆盖 —— 不用改测试。
  // 2. 全量抽取会误抓**同名但不是函数的东西**（比如 ``.row {`` 这个 CSS 类），
  //    拼起来就是 ``row { ... } function`` 这种语法错误。
  //    所以逐个用 ``new Function(code)`` 先验一遍语法，语法不过就跳过。
  const allFns = [];
  {
    // >> 这里踩了第二个坑<<
    // 原来用 ``re.exec(src)`` 在**整个字符串**上扫，
    // 但 ``extract()`` 是按 **行数组**定位的。
    // 两个坐标系不一致 → 收集到的名字交给 extract 时找不到定义行，
    // 全部 return null → 86 个函数只留下 1 个。
    // **凡是「一处按行、一处按字符」，就一定会错位。** 统一按行。
    const allLines = src.split(/\r?\n/);
    for (const L of allLines) {
      // >> 严格匹配 <<
      // 原来 ``[\w$]*`` 会把**函数体里的缩进代码**也当成函数定义 ——
      // 事实上 ``const hint = el('span','ask-hint', ... )`` 这一行
      // 被我的启发式误判成「叫 hint 的函数」，抽出来是``( const hint = ...)``。
      // 判据：必须是**行首的 function 定义**（行首只允许空白）。
      const m = L.match(/^(\s*)(async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(/);
      if (!m || (m[1] && m[1].length > 4)) continue;   // 缩进过深 → 嵌套函数，不要
      const name = m[3];
      if (/^(if|for|while|switch|catch|function)$/.test(name)) continue;
      const code = extract([name]);
      if (!code) continue;
      try { new Function(code); }
      catch { continue; }          // 语法不过 = 抓错了，跳过
      allFns.push(name);
    }
  }
  // 只加载**测得到的那批 + 它们的一层依赖**，不做全量。
  // >> 踩了第三个坑 <<
  // 试过「把 85 个函数全抽进来」，结果 RENDER-CORE 直接加载失败 ——
  // 全量代码里有 `await import(...)`、`new Worker(...)` 这类**加载期就求值**
  // 的写法，沙箱里根本没有对应东西。
  // 结论：**测试要的是「够用」，不是「齐全」**。
  // 缺哪个依赖就补哪个沙箱变量，别把整个文件搬进来。
  //>> `newTask` 原来漏了<<
  // `renderSide` 里第 2450 行调了它，而它不在名单里→
  // 沙箱缺这个函数 → `renderSide({})` 抛 `newTask is not defined`
  // → 「空数据渲染不炸」那条测试**一直是红的**。
  //
  // 教训和之前那几处一样：**一条永远失败的测试等于没有测试**，
  // 而它看起来还是在测东西。抽名单时要跟着源码的实际引用走。
  const NEEDED = Array.from(new Set(PANELS.concat([
    'switchView', 'openPanel', 'closePanel', 'renderPageView', 'renderPanelInto',
    // 技能面板的设备封装按钮引用这个入口；漏进沙箱会把整页误判成坏的。
    'openDeviceSkillModal', 'renderDeviceSkillPreview',
    'renderMarketView', 'renderSettingsView', 'currentView',
    'renderSide', 'showConnHint', 'clearConnHint', 'prefill',
    'renderTopbar', 'renderPanel', 'el', 'note', 'esc', '_pad',
    'mkIcon', 'addSys', 'clearPending',
    // renderSide 的直接依赖（它会建任务分组，点新建要走 newTask）
    'newTask',
    // >> 2026-11-12 加 <<
    // renderSide 现在把「能力/数据/系统」三组收进了 sbFold，
    // 它不在名单里 → 沙箱缺这个函数 → `renderSide({})` 抛
    // `sbFold is not defined`，「空数据不炸」那条立刻变红。
    // **新加函数要跟着 renderSide 的实际引用走，别等红了才补。**
    'sbFold',
    // >> 2026-11-13 加 <<
    // 侧栏「数字员工」那一行的计数取自 staffRoles()，
    // 不登记的话 renderSide({}) 直接 `staffRoles is not defined`。
    'staffRoles',
    // 2026-10-16 DSH 布局改版：renderSide 换成 sb* 系列帮手，
    // openPanel/closePanel 走右栏三页签 —— 名单跟着源码的实际引用走。
    'sbPanelRow', 'sbSection', 'sbRowItem', 'sbGroupHd', 'sbHint', 'newSpace',
    'showRightbar', 'hideRightbar', 'setRbPane', 'renderTraj',
    'applyColumns', 'toggleSidebar',
    // 会话栏（2026-10-15 加的常驻右栏）
    'renderSessions', 'ago', 'curSessionKey',
  ])));
  // LAYOUT / frameEl 是 const，抽取器只认 function —— 沙箱直接给等价物
  // （与上面 detail/dTitle 那批同一套做法，不是页面坏）。
  sandbox.LAYOUT = { sidebar: { w: 280, collapsed: false }, rightbar: { w: null, open: false } };
  sandbox.frameEl = (function () { const e = mkEl('div'); e.id = 'frame'; return e; })();
  const EXPORTS = NEEDED.filter(n => allFns.includes(n) || PANELS.includes(n));
  const core = extract(EXPORTS);
  if (process.env.PANEL_DEBUG) {
    console.log('[DEBUG] 源码里共', allFns.length, '个函数，本次加载', EXPORTS.length, '个');
  }
  if (process.env.PANEL_DUMP) {
  const cl = core.split('\n');
  console.log('[DUMP] core 共', cl.length, '行');
  // 每段函数前打标记，这样报错行号能直接反查到是哪个函数
  const lo = Math.max(0, Number(process.env.PANEL_LINE || 960) - 14);
  cl.slice(lo, lo + 20).forEach((l, i) => console.log((lo + i + 1) + ': ' + l.slice(0, 88)));
}
  // 逐个函数单独验证语法，坏的那个直接剔掉而不是整批失败。
  // >>为什么必须这样做<<
  // 拼接后再加载时，**任何**一个函数被截断都会让整批报 ReferenceError，
  // 而报错信息指向的是「某个函数的某一行」，跟真正的问题（抽取截断）
  // 毫无关系 —— 我为这个排查了很久，方向完全被带偏。
  // 逐个验 + 剔除坏的，至少好的那些能真跑起来，坏的那个也能被点名。
  const goodExports = [];
  const badOnes = [];
  for (const n of EXPORTS) {
    const one = extract([n]);
    if (!one) continue;
    try { new Function(one); goodExports.push(n); }
    catch (e) { badOnes.push(n); }
  }
  if (process.env.PANEL_DEBUG && badOnes.length) {
    console.log('[DEBUG] 抽取失败的函数（已剔除）:', badOnes.join(','));
  }
  // **每个函数用IIFE 包起来**再拼。
  // >> 真正的根因 <<
  // 单独 new Function(一个函数) 语法是过的，拼接后才报 ReferenceError ——
  // 因为**多个函数共用同一个作用域**，它们各自的 `const hint` / `const box`
  // 互相重名冲突（`const` 不允许重复声明）。
  // 用 `(() => { ... })()` 各自开一个作用域，冲突就没了。
  // 之前我把这个问题误判成「函数被截断」，方向偏了很久。
  // 每个函数包一层 **具名函数表达式**再拼：
  //     (function NAME(){ ...原函数体... })
  // 之所以不用 ``(() => { ... })()``：那要求我在函数体**末尾**再追加一行，
  // 一旦函数体里有 ``const x = () => {...}`` 这种嵌套，追加位置就会被算错，
  // 括号配平立刻崩（踩过：报的行号指向 renderAskCard 内部，其实是包装错了）。
  // 改成「函数声明 + 紧接着的同名赋值」就没有末尾追加的问题：
  //     (function NAME(){...}); globalThis.NAME = NAME;   ← 仍要末尾追加…
  // 所以最终方案：**不追加**，改成在拼接串的最后统一赋值，函数体完全不动。
  // 注意：``extractBody`` 已经带了 async/名字/参数，**外面不要再加 function**。
  // 加了就成了 ``function async panelCatalog()`` —— 那是语法错，
  // 报错还指向那个本来合法的函数名，看不出真实原因。
  const goodCore = goodExports.map(n =>
    'globalThis[' + JSON.stringify(n) + '] = (' + extractBody([n], n) + ');'
  ).join('\n');
  vm.runInContext(goodCore + '\n;globalThis.__api={' + goodExports.join(',') + '};',
    sandbox, { filename: 'render-core.js' });
    // 验证真的导出了 —— 「加载通过但 __api 是空的」最难查，
    // 所以立刻自检一次，别等到后面才发现。
    if (typeof sandbox.__api !== 'object' || !sandbox.__api
        || typeof sandbox.__api.switchView !== 'function') {
      const got = sandbox.__api ? Object.keys(sandbox.__api).length : 0;
      check('__api 导出成功', false,
        `导出 ${got} 个，switchView=${typeof (sandbox.__api || {}).switchView}`);
    }
} catch (e) {
  check("RENDER-CORE 能加载", false, String(e && (e.stack || e.message || e)).slice(0, 400));
  // 抽取器有已知精度限制（见文件头注释）。加载不过就**只跑页面级检查**——
  //崩在这里会让后面所有静态检查一条都跑不到，损失比跳过大得多。
  coreLoadFailed = true;
  report();
}

const api = sandbox.__api;
if (!coreLoadFailed) {

  // ---------------------------------------------------------------- 逐个面板
  console.log('\n---- 逐个面板渲染（抓抛异常）----');
  for (const p of PANELS) {
    if (typeof api[p] !== 'function') { check(p + ' 可调用', false, '不是函数'); continue; }
    const host = mkEl('div');
    // 每个面板都往这些全局取数据，给空壳就行 —— 目的是测「别抛异常」
    sandbox.PANEL = p;
    sandbox.window.__panelTarget = host;
    try {
      api[p]();
      const text = host._allText().trim();
      check(p + ' 渲染不抛异常', true);
      check(p + ' 产出了内容', text.length > 0 || host._kids.length > 0,
        '产出 0 字符 —— 打开会是空白页');
    } catch (e) {
      check(p + ' 渲染不抛异常', false, String(e && e.message || e).slice(0, 140));
    }
  }

  // ---------------------------------------------------------------- 视图切换
  console.log('\n---- 视图切换（这就是「点了没反应」）----');
  for (const v of ['market', 'mcp', 'tools', 'library', 'schedule', 'profile', 'chat']) {
    try {
      api.switchView(v);
      check("switchView('" + v + "') 真的切换了", sandbox.window.__view === v,
        '实际停在 ' + sandbox.window.__view);
    } catch (e) {
      check("switchView('" + v + "') 不抛异常", false, String(e && e.message || e).slice(0, 140));
    }
  }

  // ---------------------------------------------------------------- 抽屉
  console.log('\n---- 抽屉面板 ----');
  for (const p of ['catalog', 'skills', 'code', 'wechat']) {
    try { api.openPanel(p); check("openPanel('" + p + "')", true); }
    catch (e) { check("openPanel('" + p + "')", false, String(e && e.message || e).slice(0, 120)); }
  }

  // ---------------------------------------------------------------- 骨架
  // 这条守的是「点了没反应」的根因：
  // 导航栏原来是空 div，全部内容等 /api/state 回来才渲染。
  // 后端没起来 / 端口被占时，那个请求失败 → 左栏永远是空的 → **没按钮可点**。
  // 所以骨架必须**不依赖网络**也能渲染出来。
  console.log('\n---- 关键防回归检查（静态）----');
  check('有 ws.onerror（WS 连不上要说话）', /ws\.onerror\s*=/.test(src));
  check('有连接提示函数', /function showConnHint\s*\(/.test(src));
  // 检查「refresh 的 catch 不是空吞」。
  // >>这里踩了一个坑 << 最初的正则会**匹配到注释里那句**
  // 「原来是 catch { /* 忽略 */ }」—— 自己写的注释把自己测红了。
  // 所以先把注释剥掉再查。
  const codeNoComment = src
    .replace(/\/\*[\s\S]*?\*\//g, '')          // 块注释
    .replace(/(^|[^:])\/\/.*$/gm, '$1');       // 行注释（避开 http://）
  check('refresh 的 catch 不是空吞',
    !/catch\s*\{\s*\/\*\s*忽略\s*\*\/\s*\}/.test(codeNoComment),
    '「catch { /* 忽略 */ }」让请求失败静默 —— 就是「点了没反应」的元凶');
  // fetch 相关的 catch 才要紧（读不到会被误当成「没数据」）。
  // 像 ``try { localStorage.setItem } catch {}`` 这种辅助调用，
  // 失败无所谓，**不必一视同仁地改** —— 那会把代码搞得很脏。
  const fetchCatches = (codeNoComment.match(/catch\s*\{\s*\}/g) || []).length;
  const inlineFetch = /fetch\([^)]*\)[^;]*catch\s*\{\s*\}/.test(codeNoComment);
  check('fetch 失败不会被空catch 吞掉', !inlineFetch,
    'fetch 外面套了空 catch —— 没读到数据会被当成「本来就没有」');
  check('首屏不等 API 就 renderSide', /renderSide\(\{\}\)/.test(src));
  check('骨架在 loadSettings 之前',
    /renderSide\(\{\}\)[\s\S]{0,400}loadSettings\(\)/.test(src));

  console.log('\n---- 骨架：空数据渲染不炸 ----');
  try {
    if (typeof api.renderSide === 'function') {
      const host = mkEl('div');
      sandbox.window.__panelTarget = host;
      sandbox.PANEL = null;
      api.renderSide({});
      check('renderSide({}) 空数据不抛异常', true);
    } else {
      check('renderSide 已导出（可测）', false, '函数没抽出来');
    }
  } catch (e) {
    check('renderSide({}) 空数据不抛异常', false, String(e && e.message || e).slice(0, 120));
  }

  console.log('\n---- 设置页（防「全是占位」回归）----');
  // >> 这里有个真 bug 被抓到过 <<
  // 设置页原来调 `renderSettingSection(...)` —— **那个函数根本不存在**，
  // 于是每次都掉进 else，显示「这一项还在配置中」。
  // 真身是 `buildSettingsForm(root, onlySec)`（弹窗里那份）。
  // 所以这里断言「设置页必须调用真实存在的那个函数」。
  check('设置页调用的是真实存在的 buildSettingsForm',
    /renderSettingsView[\s\S]{0,2500}buildSettingsForm/.test(src)
    // 剥掉注释再查 —— 我写的注释里就提到了那个函数名，
    // 自己把自己测红了（第二次踩同一个坑）。
    && !/renderSettingSection/.test(codeNoComment),
    '还在调那个不存在的 renderSettingSection → 设置页会全是占位文字');
  check('buildSettingsForm 支持按区块筛选',
    /function\s+buildSettingsForm\s*\(\s*root\s*,\s*onlySec\s*\)/.test(src));
  check('设置页接了区块映射表', /SEC_OF\s*=/.test(src));

  console.log('\n---- 思考强度：字点选，不是滑动块 ----');
  check('没有 range 滑动块', !/<input[^>]*type=["']?range/.test(src),
    '用户明确要求「不改成滑动的，改成点字符切换」');
  check('有 5 档（低/中/高/超高/极致）',
    /EFF_LABEL\s*=\s*\[[^\]]*超高[^\]]*极致/.test(src));
  check('有 EFF_SEND 映射表', /EFF_SEND\s*=/.test(src));
  check('提交时用的是 EFF_SEND 而不是 EFF',
    /reasoning_effort:\s*EFF_SEND\[/.test(src),
    '直接把界面档位发出去，后端会把超高/极致清空 —— 用户点了却没生效');

  // 抽取器有已知精度限制：它按名字 + 括号配平抓函数，遇到
  //   · 单行函数（``function f() { return 1; }``）
  //   · 函数体里有裸 ``{ }``（模板串、正则）
  // 会截断，把后半段留成顶层代码。
  //
  // 2026-10-13 踩过：抽 renderAskCard 截断 → 报 ``a is not defined``，
  // **排查了很久以为页面坏了，其实页面完全正常**（用 vm.Script 验过）。
  //
  // 正解：页面级语法检查用下面这个独立检查（它读整个 script，权威），
  // 面板级测试只覆盖抽取器能可靠处理的那批函数。
} else {
  console.log('  （RENDER-CORE 加载失败，跳过面板级测试）');
}
console.log('\n---- 询问（AI 不确定时问人）----');
check('有询问卡片渲染函数', /function\s+renderAskCard\s*\(/.test(src));
check('卡片在消息流里渲染（不是弹窗）',
  /meta\s*&&\s*meta\.ask/.test(src) && /renderAskCard\(/.test(src),
  '询问必须嵌在消息里 —— 弹窗会打断用户正在打的字');
check('有勾选项容器', /ask-opts/.test(src));
check('有「下一步」按钮', /下一步/.test(src));
check('有补充建议输入框', /ask-extra/.test(src));
check('补充框是选填（placeholder 说明可留空）',
  /可不填|可以不填|不填也/.test(src),
  '用户要求「不一定要填，但肯定要有」');
check('提交走独立接口', /api\/ask\/answer/.test(src));
check('没勾选时不给发（要有提示）', /先勾一个|请先选择|至少选一个/.test(src));

report();

function report() {
  console.log('\n----------------------------------');
  console.log('结果：' + (pass + fail === 0 ? 0 : pass) + '/' + (pass + fail) + ' 通过');
  if (fails.length) {
    console.log('\n不通过：');
    fails.forEach(f => console.log('  · ' + f));
  }
  process.exit(fail ? 1 : 0);
}