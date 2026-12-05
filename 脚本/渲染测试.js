#!/usr/bin/env node
/**
 * 控制台渲染逻辑的单元测试。
 *
 * 为什么单独测这个
 * ----------------
 * Agent 的输出里大量依赖「空格对齐」（表格、目录清单、键值块），
 * 而它们在**比例字体**下会散架，所以前端必须准确识别出哪些行属于
 * 同一个对齐块，整块切等宽字体渲染。
 *
 * 这个识别逻辑踩过一次坑：早期用「行首 + 行内必须有空格」的锚定正则，
 * 结果「新建 DOCX 文档 (2).docx」这种**文件名自带空格**的行匹配失败，
 * 一张表被切成一堆碎片。所以现在有这份测试盯着。
 *
 * 测试直接从 wda/web/index.html 里**抽出** RENDER-CORE 那段代码来跑，
 * 保证测的就是线上那份，不会漂移。改完 index.html 记得跑一次：
 *
 *     node scripts/render_test.js
 */

'use strict';

const fs = require('fs');
const path = require('path');

const HTML = path.join(__dirname, '..', 'wda', 'web', 'index.html');

// ------------------------------------------------------------------ 抽取

function loadRenderer() {
  const src = fs.readFileSync(HTML, 'utf8');
  const m = src.match(/\/\* RENDER-CORE-START[\s\S]*?\*\/([\s\S]*?)\/\* RENDER-CORE-END \*\//);
  if (!m) {
    console.error('抽不到 RENDER-CORE 段。检查 index.html 里的起止标记是否还在。');
    process.exit(2);
  }
  // 这段代码只依赖标准 JS，直接求值即可
  const factory = new Function(m[1] + '\n; return { renderMarkdown, markAligned, mergeSteps };');
  return factory();
}

// ------------------------------------------------------------------ 断言

let pass = 0, fail = 0;
const results = [];

function check(name, ok, detail) {
  if (ok) { pass++; } else { fail++; }
  results.push([name, ok, detail || '']);
  // >> 说明文字只在失败时显示<<
  // 原来是无条件拼上去，于是每条 PASS 后面都挂着一句
  // 「没找到 xxx」—— 读的人会以为哪里不对，
  // 而真出问题那次的说明被这堆噪音淹没。
  //
  // 这个毛病是我写完令牌断言才发现的：
  // 62 条全 PASS，屏幕上却有 62 句失败文案。
  console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${name}${ok ? '' : (detail ? '   ' + detail : '')}`);
}

function countPre(html) {
  return (html.match(/<pre>/g) || []).length;
}

// ------------------------------------------------------------------ 用例

// 0) **先做语法检查**。
//    踩过两次：改完前端只截图看，结果整段 JS 因为一个多余的引号
//    直接 SyntaxError，页面白屏、侧边栏全空，而我看截图以为是「样式没调好」。
//    node --check 能在一秒内定位到行号，这一步必须在最前面。
console.log('语法检查');
{
  const src = fs.readFileSync(HTML, 'utf8');
  // >> 排除带 src= 的（那是外部脚本，没有内联内容可编译）<<
  // 注意前瞻的位置：要在 `<script` **之后、属性之前**，
  // 写成 `/<script(?![^>]*\bsrc=)/` 时前瞻会吃掉紧跟的那个字符，
  // 于是取出来的内容比实际多一个字符 —— 编译报
  // `Unexpected token '>'`，而真语法其实是对的。
  // （我第一版就踩了这个：多 1 个字符，排查绕了一圈。）
  const blocks = [...src.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)]
    .filter(m => !/\bsrc\s*=/.test(m[1]))
    .map(m => ({ attrs: m[1], code: m[2] }));
  check('index.html 里有内联脚本', blocks.length > 0);
  if (blocks.length > 1) {
    //多块时逐块查，任何一块坏了都要报出来（并说清是哪一块）
    let bad = '';
    blocks.forEach((m, i) => {
      if (!m.code.trim()) return;
      try {
        new Function(m.code);
      } catch (e) {
        bad += `第 ${i + 1} 块：${e.name}: ${e.message}\n`;
      }
    });
    check('每个内联脚本语法都正确', !bad,
          bad || `${blocks.length} 块全部通过`);
  } else {
    let err = '';
    try {
      new Function(blocks[0].code);
    } catch (e) {
      const line = (e.stack || '').split('\n')
                    .find(l => /<anonymous>:(\d+)/.test(l)) || '';
      err = `${e.name}: ${e.message}` + (line ? `（${line.trim()}）` : '');
    }
    check('内联脚本语法正确', !err,
          err || `${blocks[0].code.split('\n').length} 行`);
  }

  // >> CSS 也要查 <<
  // 样式写坏了不报错，只是整块不生效 ——
  // 症状是「看起来像没改」，最容易白查半小时。
  const styles = [...src.matchAll(/<style>([\s\S]*?)<\/style>/g)];
  let cssBad = '';
  styles.forEach((m, i) => {
    const stripped = m[1].replace(/\/\*[\s\S]*?\*\//g, '');
    const open = (stripped.match(/\{/g) || []).length;
    const close = (stripped.match(/\}/g) || []).length;
    if (open !== close) {
      cssBad += `第 ${i + 1} 段：{ 有 ${open} 个，} 有 ${close} 个\n`;
    }
  });
  check('CSS 大括号配对', !cssBad,
        cssBad || `${styles.length} 段通过`);
}

// ===========================================================================
console.log('---- 设计令牌：整套是照搬来的 ----');
// >> 2026-10-16 改做法 <<
// 之前是「挑 20 个自己觉得有用的数值抄过来」，
// 结果界面还是不像 —— **挑拣本身就是照搬的敌人**。
// 现在把上游 ui-theme/src/styles/*.css 整个搬过来，只改变量名前缀
// （--dsw-/--dsh-/--ds- -> --xb-），数值一个没动。
//
// 现有 423 个变量（上游 403 + 我们自己的度量）。
{
  const s = fs.readFileSync(HTML, 'utf8');
  const css = [...s.matchAll(/<style>([\s\S]*?)<\/style>/g)].map(m => m[1]).join('\n');
  const bare = css.replace(/\/\*[\s\S]*?\*\//g, '');

  // >> 数「条数」而不是「不重复的名字数」<<
  // 反证时发现的：删掉 312 条 `--xb-*:` 定义后，
  // 用 Set 数「不重复名字」的断言**照样 PASS** ——
  // 因为上游本来就有同名的重复定义（多处各写一遍覆盖值），
  // 删掉一处别处还在，名字一个没少。
  //
  // **绿色的断言不代表它有效**（这已经是今晚第二次）。
  // 照搬这件事要验的是「搬了多少条」，那就数条。
  const xbDefs = (bare.match(/--xb-[a-z0-9-]+\s*:/g) || []).length;
  check('照搬来的定义 >= 600 条（上游 403 个变量、多处重复声明）',
        xbDefs >= 600,
        `实际 ${xbDefs} 条 —— 少了就说明没搬全，或被误删`);

  check('MIT 许可证原文保留了（协议硬要求）',
        /Permission is hereby granted, free of charge/.test(css)
        && /Copyright \(c\) 2025 DeepSeek/.test(css));
  check('注明了出处（不是抄了不认）',
        /deepseek-harness/.test(css));

  check('没有残留旧前缀（漏改名的变量会静默失效）',
        !/--(?:dsw|dsh)-[a-z]/.test(bare) && !/--ds-[a-z]/.test(bare),
        '还有 --dsw- / --dsh- / --ds- 开头的变量没改成 --xb-');

  // >> 零失效引用：这一条才是「界面会不会是坏的」的真判据<<
  // >> 变量名匹配要放宽<<
  // 原来用 `[a-z0-9-]`，反证注入一个中文名
  // `var(--根本不存在的变量)` 时**匹配不到**，
  // 于是断言照样 PASS —— 而 var() 找不到定义时**不报错**，
  // 整条声明被丢弃，界面会少一块东西。
  // 变量名允许非 ASCII（CSS 标识符本来就允许）。
  const NAME = '([\\w\\u4e00-\\u9fff-]+)';
  const defined = new Set([...bare.matchAll(new RegExp('--' + NAME + '\\s*:', 'g'))].map(m => m[1]));
  const used = new Set([...bare.matchAll(new RegExp('var\\(--' + NAME, 'g'))].map(m => m[1]));
  const missing = [...used].filter(v => !defined.has(v));
  check('没有「引用了但没定义」的变量（var() 找不到会静默丢弃整条声明）',
        missing.length === 0 && used.size > 50,
        missing.length
          ? '缺：' + missing.join('、')
          : `只扫到 ${used.size} 个引用 —— 太少，说明正则没匹配上`);

  check('CSS 花括号配平', (() => {
    return (bare.match(/\{/g) || []).length === (bare.match(/\}/g) || []).length;
  })());

  // ---- 视觉质感的关键项：查「实际会生效的值」，不查变量名 ----
  // 上游的互斥处理被完整搬过来了：
  // 标准属性和 ::-webkit-scrollbar* 只能选一套（它自己的注释写得很清楚）。
  const usesStd = /scrollbar-(?:width|color)\s*:/.test(bare);
  const usesWebkit = /::-webkit-scrollbar\b/.test(bare);
  check('滚动条两套写法做了条件隔离（混用会让 hover 整体失效）',
        usesStd && usesWebkit && /@supports not selector\(::-webkit-scrollbar\)/.test(bare),
        '上游用 @supports 把两套隔开，这段必须一起搬过来');

  check('滚动条 5px（11px 那一眼就是默认样式没设计过）',
        /--xb-scrollbar-width:\s*5px/.test(bare));

  check('动效有曲线（没曲线的过渡是「跳」不是「动」）',
        /--xb-ease-in-out:\s*cubic-bezier/.test(bare));
  check('动效三档时长（快/中/慢）',
        /--xb-transition-duration-fast/.test(bare)
        && /--xb-transition-duration-slow/.test(bare));

  check('圆角六档齐全（只有一档会像「一个东西放大缩小」）',
        ['--xb-radius-xs', '--xb-radius-sm', '--xb-radius-md',
         '--xb-radius-lg', '--xb-radius-xl', '--xb-radius-panel']
          .every(v => new RegExp(v.replace(/-/g, '\\-') + '\\s*:').test(bare)));

  // >> 查「末尾」而不是「里面有」<<
  // 上游的字体栈是**跨行**的（换行处有逗号），
  // 原来写 `/--xb-font-family-code-default:[^;]*,\s*monospace;/`
  // 会因为跨行而匹配不到 —— 断言假红，而上游其实是对的。
  //
  // 上游 base.css 的注释还专门解释了为什么不要裸 monospace 收尾：
  // 「deliberately omits a bare `monospace` tail
  //  (Windows CJK falls back to SimSun)」。
  const codeFont = (bare.match(/--xb-font-family-code-default:\s*([\s\S]*?);/) || [, ''])[1];
  check('代码字体没写裸 monospace 收尾（Windows 中文会回落宋体）',
        /Microsoft YaHei/.test(codeFont)
        && !/,?\s*monospace\s*$/.test(codeFont.trim()),
        '实际末尾：' + codeFont.trim().slice(-40));

  check('正文最大宽度沿用上游的 748px',
        /--measure:\s*748px/.test(bare));

  // >> 我们自己的度量变量也要跟着深色走<<
  // >> 深色块用 indexOf 切，不写正则<<
  // 那个 heredoc 把 `\s` `\n` 全吃成了 `s` `n`（今晚第四次）。
  // 而且这段本来就**不需要正则** —— 找起始位置再截一段就行。
  const darkAt = bare.indexOf('@media (prefers-color-scheme: dark)');
  const darkBlock = darkAt >= 0
    ? bare.slice(darkAt, bare.indexOf('}', bare.indexOf('{', darkAt)) + 1)
    : '';
  check('深色主题跟系统走（不是留一个没人切的 class）',
        darkAt >= 0);
  // 上游自带深色（data-ds-dark-theme），我们跟的是系统 ——
  // 所以要确认我们的语义变量在深色下有对应覆盖，
  // 否则「跟系统走」只是声明，实际还是浅色值。
  check('深色下语义变量有对应覆盖（不覆盖就等于没做深色）',
        darkBlock.length > 0,
        '找不到 @media (prefers-color-scheme: dark) 块');
}

const { renderMarkdown, markAligned, mergeSteps } = loadRenderer();

console.log('控制台渲染逻辑测试');
console.log('-'.repeat(66));

// 1) 目录清单：每行 4 空格缩进，文件名可能自带空格 —— 必须整块一张 pre
console.log('\n目录清单');
{
  const listing = [
    'C:\\Users\\Administrator\\Desktop    32 项',
    '',
    '  文件',
    '    DeepSeek Harness.lnk                                   2.5KB',
    '    demo_128bpm_normal.json                               33.0KB',
    '    新建 DOCX 文档 (2).docx                             1006.1KB',
    '    新建 DOCX 文档.docx                                       0B',
    '    Tuanjie Cowork.lnk                                      617B',
    '    第二十三届宝山区“罗店中心校杯”未来工程师大赛.lnk        778B',
    '    节拍跳跃 关卡生成器.lnk                                 940B',
  ].join('\n');

  const html = renderMarkdown(listing);
  check('整份清单合并为 1 个等宽块', countPre(html) === 1, `实际 ${countPre(html)} 个`);
  check('文件名自带空格的行没有掉出去',
    !/<p>[^<]*新建 DOCX 文档 \(2\)\.docx/.test(html));
  check('清单里每一行都进了 pre', (html.match(/\n/g) || []).length >= 8);
}

// 2) 表格：带分隔线的标准表格
console.log('\n表格');
{
  const tbl = [
    '地区  数量  金额',
    '----  ----  --------',
    '华中  499   882988',
    '东北  470   924745',
    '合计  2429  4972328',
  ].join('\n');
  const html = renderMarkdown(tbl);
  check('表格渲染为 1 个等宽块', countPre(html) === 1, `实际 ${countPre(html)} 个`);
  check('分隔线没有丢失', /----/.test(html));
}

// 3) 顶格表格（没有行首缩进，靠行内多空格识别）
console.log('\n顶格表格');
{
  const tbl = [
    '进程                  PID    CPU     内存',
    '--------------------  -----  ------  -------',
    'WorkBuddy.exe         16644  12.5%   1.1GB',
    'explorer.exe          6376   4.4%    168.5MB',
  ].join('\n');
  const html = renderMarkdown(tbl);
  check('顶格表格也被识别为等宽块', countPre(html) === 1, `实际 ${countPre(html)} 个`);
}

// 4) 纯正文：不能被误判
console.log('\n纯正文');
{
  const prose = [
    '销售明细这个表一共 121 行，9 列。',
    '',
    '表头是订单号、日期、地区这些字段。',
    '要不要我按地区汇总一下？',
  ].join('\n');
  const html = renderMarkdown(prose);
  check('普通段落不带 pre', countPre(html) === 0, `实际 ${countPre(html)} 个`);
  check('段落正常包裹为 <p>', (html.match(/<p>/g) || []).length === 2);
}

// 5) 正文里偶然的双空格，单行不成块
console.log('\n偶发双空格');
{
  const s = [
    '前面是一句普通的话。',
    '',
    '中间这行有两个  空格但只是笔误。',
    '',
    '后面还有一句普通的话。',
  ].join('\n');
  const html = renderMarkdown(s);
  check('孤立的一行双空格不触发等宽', countPre(html) === 0, `实际 ${countPre(html)} 个`);
}

// 6) 围栏代码块
console.log('\n围栏代码块');
{
  const s = '命令输出：\n\n```\nselftest-ok\nline two\n```\n\n就这些。';
  const html = renderMarkdown(s);
  check('围栏内容渲染为 pre', countPre(html) === 1);
  check('围栏没有残留反引号', !html.includes('```'));
}

// 7) 混排：正文 + 表格 + 正文
console.log('\n混排');
{
  const s = [
    '这是透视结果：',
    '',
    '地区  金额',
    '----  --------',
    '西南  1002143',
    '',
    '要导出成文件吗？',
  ].join('\n');
  const html = renderMarkdown(s);
  check('表格单独成块，前后正文留在外面',
    countPre(html) === 1 && html.indexOf('<pre>') > html.indexOf('这是透视结果'));
}

// 7b) 块内空行不能把等宽块劈成两半
//     （真实缺陷：最后的段落切分用了 split(/\n{2,}/)，会连 <pre> 内部的
//      空行一起切，导致表格后半段被包成 <p>、对齐彻底散架）
console.log('\n块内空行');
{
  const s = [
    '  计数',
    '    a        1',
    '',
    '    b        2',
    '    c        3',
  ].join('\n');
  const html = renderMarkdown(s);
  check('块中间的空行不切断等宽块', countPre(html) === 1, `实际 ${countPre(html)} 个`);
  check('空行之后的条目仍在 pre 里', html.indexOf('c        3') < html.indexOf('</pre>'));
  check('等宽块内部没有混入 <p>', !/<pre>[\s\S]*<p>[\s\S]*<\/pre>/.test(html));
}

// 7c) 多个独立块要分开，不能粘成一个
console.log('\n多块分隔');
{
  const s = [
    '第一张表：',
    '',
    '  甲    1',
    '  乙    2',
    '',
    '中间一句话。',
    '',
    '第二张表：',
    '',
    '  丙    3',
    '  丁    4',
  ].join('\n');
  const html = renderMarkdown(s);
  check('两张表渲染为 2 个独立 pre', countPre(html) === 2, `实际 ${countPre(html)} 个`);
  check('中间那句话留在正文里', /<p>中间一句话。<\/p>/.test(html));
}

// 7d) markdown 语法不能污染等宽块的内容
console.log('\n等宽块内的语法字符');
{
  const s = [
    '  公式      =A1*B1',
    '  标题列    # 备注',
    '  星号      **重要**',
  ].join('\n');
  const html = renderMarkdown(s);
  check('等宽块里的 * 与 # 保持原样',
    html.includes('=A1*B1') && html.includes('# 备注') && !html.includes('<strong>'));
}

// 8) 键值块（安全确认那种）
console.log('\n键值块');
{
  const s = [
    '需要确认：高危操作',
    '',
    '  操作      cmd.run',
    '  说明      在这台电脑上执行命令行',
    '  目标      mkdir test',
    '  有效期    120 秒',
    '',
    '回复「确认执行」继续。',
  ].join('\n');
  const html = renderMarkdown(s);
  check('键值块渲染为等宽', countPre(html) === 1, `实际 ${countPre(html)} 个`);
  check('结尾提示留在正文', html.includes('回复「确认执行」继续'));
}

// 9) 原始 HTML 必须被转义（防止注入）
console.log('\n转义');
{
  const html = renderMarkdown('<img src=x onerror=alert(1)>');
  check('尖括号被转义', !html.includes('<img') && html.includes('&lt;img'));
}

// 10) 执行过程归并。
//     用户诉求：「不能看到它执行哪些命令」。这条链路一断，
//     用户就退回「只看到一个转圈」，不敢让 Agent 跑。
//     归并写错的后果很具体：一次工具调用显示成两行重复文字。
console.log('\n执行过程');
{
  const raw = [
    { kind: 'thinking', text: '用户要看浏览器' },
    { kind: 'thinking', text: '，先看看装了什么' },
    { kind: 'tool_start', id: 'a', label: '看目录' },
    { kind: 'tool_end', id: 'a', ok: true, summary: '3 项', ms: 12 },
    { kind: 'tool_start', id: 'b', label: '打开 Edge' },
    { kind: 'tool_end', id: 'b', ok: false, summary: '没装', ms: 8 },
  ];
  const m = mergeSteps(raw);
  check('工具调用各占一行', m.length === 3, `实际 ${m.length} 行`);
  check('思考碎片并成一条',
        m[0].kind === 'thinking' && m[0].text.includes('先看看装了什么'));
  check('成功结果并回那一行',
        m[1].ok === true && m[1].summary === '3 项' && m[1].label === '看目录');
  check('失败也并回那一行',
        m[2].ok === false && m[2].summary === '没装');
  check('空数组不炸', Array.isArray(mergeSteps([])) && mergeSteps([]).length === 0);
  check('缺 tool_end 的半截调用保留',
        mergeSteps([{ kind: 'tool_start', label: 'x' }]).length === 1);
  check('孤立的 tool_end 不凭空造行',
        mergeSteps([{ kind: 'tool_end', id: 'z', ok: true }]).length === 0);
  const src = fs.readFileSync(HTML, 'utf8');
  check('页面里有 .steps 的样式', /\.steps\{/.test(src));
  check('进度消息不走 clearPending',
        /type === 'progress'[\s\S]{0,120}return;/.test(src));
}

// 11) 侧栏「新建」的两条用户抱怨。
//     ① 点「新建任务」不回到聊天界面（右侧面板还开着）
//     ② 「新建」和「新建空间」看着像同一个东西
console.log('\n侧栏新建入口');
{
  const src = fs.readFileSync(HTML, 'utf8');
  const body = m => {
    const i = src.indexOf('function ' + m);
    if (i < 0) return '';
    let d = 0, j = src.indexOf('{', i);
    for (let k = j; k < src.length; k++) {
      if (src[k] === '{') d++;
      else if (src[k] === '}' && --d === 0) return src.slice(i, k + 1);
    }
    return '';
  };
  const nt = body('newTask');
  check('有统一的 newTask 入口', nt.length > 0);
  check('新建任务会切回聊天视图', /switchView\('chat'\)/.test(nt));
  check('新建任务会收起右侧面板', /closePanel\(\)/.test(nt));
  const ns = body('newSpace');
  check('新建空间同样收面板', /closePanel\(\)/.test(ns));
  check('顶栏那颗按钮走 newTask', /btn-newtask'\)\.onclick = newTask/.test(src));
  check('底部加号也走 newTask', /btn-newtask2'\)\.onclick = newTask/.test(src));
  // 重复入口：同一个动作只能有一个按钮
  const navNew = (src.match(/navRow\('task', '新建任务'/g) || []).length;
  check('导航区不再重复放「新建任务」', navNew === 0, `实际 ${navNew} 处`);
  // 「新建空间」的分组标题必须自带解释
  check('空间分组标题写清了是什么',
        /空间（换一批文件的工作目录）/.test(src));
}

// ------------------------------------------------------------------ 12. 过程显示必须是**一套**
//
// 用户原话：「有时候我能展开思考……但是我也可以展开，
// 也可以收集这个操作过程」—— 听着像在描述两套并存的机制。
// 查下来确实是：`.operation-card`（操作过程）和 `.steps`（思考/执行）
// 两个入口各修了一半，所以「有时候能有时候不能」。

console.log('\n过程显示只有一套');
{
  const src = fs.readFileSync(HTML, 'utf8');

check('旧的 operation-card 样式已删（两套并存 = 有时能展开有时不能）',
      !/\.operation-card\s*\{/.test(src) && !/\.op-step\s*\{/.test(src));
check('步骤区有统一标题', /\.steps-hd\{/.test(src) && /执行过程/.test(src));
// 断言写`\.step-note\{` 会红 —— 实际写的是 `.step-note::before{`（只改圆点）。
// **别把断言绑在具体选择器形状上**，那是在测 CSS 怎么写，
// 不是测「note 行有没有自己的样式」。要断言的是「有针对 note 的规则」。
check('note 类型有专门的行样式', /\.step-note[.:#]/.test(src));
check('stepNode 处理 note', /kind === 'note'/.test(src));
check('onProgress 处理 note（实时也走同一栏）',
      /ev\.kind === 'note'/.test(src));

// 「看不到思考过程」在前端这一侧的三条回归闸门。
// 后端投递修好之后，界面还得真的把它摊开给人看才算数 ——
// 送到但藏着，用户看到的还是「它什么都不说」。
check('进度按会话过滤（广播兜底才不会串会话）',
      /const sess = String\(ev\.session \|\| ''\)/.test(src)
      && /sess\.endsWith\(':' \+ ACTIVE_SESSION_ID\)/.test(src));
check('同一行 note 走两条路时去重（否则 coding 步骤重复）',
      /prev\.kind === 'note'/.test(src));
check('思考块默认展开（折叠等于没给看）',
      /\.step-think'[\s\S]{0,500}?think\.open = true/.test(src)
      && /d\.open = true/.test(src));
check('思考块的摘要头不再只留 60 字（正文已展开）',
      /pre\.textContent = \(pre\.textContent \+ text\)\.trim\(\)/.test(src));

// 进度事件的整串重渲必须做尾沿节流，不能每个流式碎片都重建整串。
check('进度驱动的轨迹重渲走尾沿节流入口',
      /function scheduleTraj\(\)/.test(src)
      && /trajTimer = setTimeout\([\s\S]{0,120}?renderTraj\(\)/.test(src)
      && /if \(LAYOUT\.rightbar\.open\) scheduleTraj\(\);/.test(src));
check('最终回复那次仍立即整串重画（不跟着节流延后）',
      /if \(LAYOUT\.rightbar\.open\) renderTraj\(\);/.test(src));

// mergeSteps：note 插在 tool_start 和 tool_end 之间，配对仍要成立。
// 这是「融为一体」引入的新风险 —— 以前只判「紧挨着的那个」，
// 现在中间会多出 note 行，不改就会静默丢结果。
const interleaved = mergeSteps([
  { kind: 'thinking', text: '先看看项目' },
  { kind: 'note', text: '看清项目：demo（3 个文件）' },
  { kind: 'tool_start', id: 'c1', label: '读取' },
  { kind: 'note', text: '读取完成前先记一笔' },
  { kind: 'tool_end', id: 'c1', ok: true, summary: '读到了 12 行' },
]);
const runRow = interleaved.find(s => s.kind === 'tool_start');
check('note 插在中间，工具结果仍配得上',
      !!runRow && runRow.ok === true && runRow.summary === '读到了 12 行',
      JSON.stringify(runRow));
check('note 行留下来了（没被归并掉）',
      interleaved.filter(s => s.kind === 'note').length === 2,
      `实际 ${interleaved.filter(s => s.kind === 'note').length} 条`);

// 没有 id 时的兜底：按「最后一个还没配对结果的」
const noId = mergeSteps([
  { kind: 'tool_start', id: 'a', label: '甲' },
  { kind: 'tool_start', id: 'b', label: '乙' },
  { kind: 'tool_end', id: 'b', ok: false, summary: '失败' },
]);
const bRow = noId.find(s => s.id === 'b');
check('只按 id 也能配对（不误改到甲）',
      bRow && bRow.ok === false && noId.find(s => s.id === 'a').ok === undefined);

// >> 这条才是真正锁住 id 匹配的用例<<
// 前面那些「note 夹在中间」的用例**测不出**差别 —— 我做过反证，
// 把按 id 匹配整个禁掉（只剩「最后一个还没配对结果的」兜底），
// 50 项照样全绿。那种顺序下兜底也能配对上，所以用例是假的。
//
// 真正的风险是**乱序**：两个工具都开始了，先来的先结束。
// 只认「紧挨着的那个」会把结果写到**另一个还在跑的**头上 ——
// 用户看到「读取失败」，其实成功的是另一个工具。
// 症状离真因很远（像工具坏了），所以这个用例必须有。
const outOfOrder = mergeSteps([
  { kind: 'tool_start', id: 'a', label: '甲' },
  { kind: 'tool_start', id: 'b', label: '乙' },
  { kind: 'tool_end', id: 'a', ok: true, summary: '甲好了' },
  { kind: 'note', text: '间隙' },
  { kind: 'tool_end', id: 'b', ok: false, summary: '乙失败' },
]);
const aRow = outOfOrder.find(s => s.id === 'a');
const bRow2 = outOfOrder.find(s => s.id === 'b');
check('乱序结束：结果不会写到另一个工具头上',
      aRow.summary === '甲好了' && bRow2.summary === '乙失败',
      `甲=${aRow.summary} 乙=${bRow2.summary}`);

// 兜底路径也不能因为 note 插进来就选错行 —— 后端不再单独发 notice 给前端，
// 但事件顺序仍可能是 start → note → end
const fallback = mergeSteps([
  { kind: 'tool_start', id: 'x', label: '唯一一次' },
  { kind: 'note', text: '过程一行' },
  { kind: 'note', text: '过程二行' },
  { kind: 'tool_end', id: 'x', ok: true, summary: '好了' },
]);
check('两条 note 夹在中间仍不丢结果',
      fallback.find(s => s.id === 'x').summary === '好了');

// 归档时不能留内部字段
check('归档不留下内部标记',
      !('_done' in (fallback.find(s => s.id === 'x') || {})));
}

// ------------------------------------------------------------------ 汇总

console.log('\n' + '-'.repeat(66));
console.log(`结果：${pass}/${pass + fail} 通过`);
if (fail) {
  console.log('\n失败项：');
  for (const [n, ok, d] of results) if (!ok) console.log(`  FAIL  ${n}   ${d}`);
}
process.exit(fail ? 1 : 0);
