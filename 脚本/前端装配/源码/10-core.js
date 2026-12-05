/* ==========================================================================
   10-core.js — 基础工具：esc/fmt/markdown/连接/conn提示/询问卡
   取自原 app.js 第 2-338 行（连续区间，顺序未改）
 ========================================================================== */

function renderAskCard(a) {
  const box = el('div', 'ask-card');
  box.dataset.askId = a.id || '';

  // 问题
  const h = el('div', 'ask-q');
  h.innerHTML = '<span class="ask-tag">需要你定一下</span>'
    + '<b>' + esc(a.question || '') + '</b>';
  box.appendChild(h);

  // 为什么问 —— 让人知道这个不确定会影响到什么
  if (a.reason) {
    box.appendChild(el('div', 'ask-reason', a.reason));
  }

  // 选项：单选（勾选语义），但外观是 WorkBuddy 的分段按钮
  const opts = el('div', 'ask-opts');
  const btns = [];
  (a.options || []).forEach(o => {
    const b = el('button', 'ask-opt');
    b.type = 'button';
    b.innerHTML = '<span class="ask-tick"></span>'
      + '<span class="ask-ot">' + esc(o.text || '') + '</span>'
      + (o.hint ? '<span class="ask-oh">' + esc(o.hint) + '</span>' : '');
    b.onclick = () => {
      btns.forEach(x => x.classList.remove('on'));
      b.classList.add('on');
    };
    btns.push(b);
    opts.appendChild(b);
  });
  box.appendChild(opts);

  // 补充建议：可以留空，但**必须存在** ——
  // 让模型被迫说「我建议 X，因为…」这一句往往就是用户真正要的信息。
  const wrap = el('div', 'ask-extra-wrap');
  wrap.innerHTML = '<label>补充（可不填）</label>';  const ta = el('textarea', 'ask-extra');
  ta.rows = 2;
  ta.placeholder = a.suggest
    ? ('模型建议：' + a.suggest + '　—— 不同意可以在这里改')
    : '还有别的要求吗';
  wrap.appendChild(ta);
  box.appendChild(wrap);

  // 下一步
  const bar = el('div', 'ask-bar');
  const hint = el('span', 'ask-hint',
    a.suggest ? ('建议：' + a.suggest) : '至少选一个');
  const next = el('button', 'btn p', '下一步');
  next.type = 'button';
  next.onclick = async () => {
    const on = btns.find(x => x.classList.contains('on'));
    if (!on) {
      hint.textContent = '先勾一个';
      hint.classList.add('warn');
      return;
    }
    next.disabled = true;
    next.textContent = '发送中…';
    const picked = on.querySelector('.ask-ot').textContent;
    try {
      const r = await (await fetch('/api/ask/answer', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          // ask_id 必须带：一次可能有好几张卡片，
          // 后端要靠它知道「你答的是哪一张」。
          // 不带就退回队首 —— 那会把答案贴到别的卡片的问题上。
          ask_id: a.id || '',
          reply_to: a.operation_id || '', picked, extra: ta.value.trim(),
          uid: UID,
          session_id: ACTIVE_SESSION_ID || '',
        }),
      })).json();
      if (!r.ok) {
        hint.textContent = r.error || '提交没成功';
        hint.classList.add('warn');
        next.disabled = false;
        next.textContent = '下一步';
        return;
      }
      hint.textContent = '已发送';
      hint.classList.remove('warn');
      box.classList.add('done');
      if (r.remaining) {
        // 还有没答的：说清楚，别让用户以为一次就答完了。
        hint.textContent = `已发送，还有 ${r.remaining} 个问题没答`;
      }
    } catch (err) {
      hint.textContent = '发不出去：' + (err && err.message || err);
      hint.classList.add('warn');
      next.disabled = false;
      next.textContent = '下一步';
    }
  };
  bar.appendChild(hint);
  bar.appendChild(next);
  box.appendChild(bar);
  return box;
}
(() => {
  const $ = id => document.getElementById(id);
  const log = $('log'), input = $('input'), sendBtn = $('send'), side = $('side');
  const detail = $('detail'), dTitle = $('d-title'), dBody = $('d-body');

  /* 面板渲染目标：默认是右侧抽屉，切到主区视图时临时改指主区。
     为什么要这层：panelXxx 全都往 dBody 写，而 dBody 是 const。
     —— 内容「该放哪儿」是布局问题，不该让每个面板函数各写一遍。 */
  let __panelTarget = null;
  /** 当前该往哪写：__panelTarget 指定了就用它，否则用抽屉。 */
  const DB = new Proxy({}, {
    get(_t, prop) {
      const target = window.__panelTarget || dBody;
      const v = target[prop];
      return typeof v === 'function' ? v.bind(target) : v;
    },
    set(_t, prop, value) {
      const target = window.__panelTarget || dBody;
      target[prop] = value;
      return true;
    },
  });
  const gauge = $('gauge'), gaugeFill = $('gauge-fill'), gaugeTxt = $('gauge-txt');
  const controlEl = $('control');

  const UID = localStorage.getItem('wda_uid') || (() => {
    const u = 'local-' + Math.random().toString(36).slice(2, 8);
    localStorage.setItem('wda_uid', u); return u;
  })();

  const AVATAR = `<svg viewBox="0 0 32 32" aria-hidden="true" role="img"><defs><linearGradient id="xb-brand-gradient-avatar" x1="4" y1="28" x2="28" y2="4" gradientUnits="userSpaceOnUse"><stop stop-color="#123a91"/><stop offset="1" stop-color="#3977f2"/></linearGradient></defs><rect x="1" y="1" width="30" height="30" rx="9" fill="url(#xb-brand-gradient-avatar)"/><circle cx="10" cy="8.5" r="2" fill="#9be6bf"/><circle cx="22" cy="8.5" r="2" fill="#bcd4ff"/><path d="M16 7.2v7.5c0 3.4-1.4 6.4-4.2 9.1M16 14.8c3.4-1.7 6.8-.6 7 1.8.1 2.2-1.7 3.9-4.7 4.2" fill="none" stroke="#fff" stroke-width="2.35" stroke-linecap="round" stroke-linejoin="round"/><path d="M11.7 25h8.6" stroke="#9be6bf" stroke-width="1.65" stroke-linecap="round"/></svg>`;

  let ws = null, retry = 0, alive = false, pendingEl = null, lastUserChars = 0;
  let ACTIVE_SESSION_ID = '';
  let ST = {};           // 最近一次 /api/state
  try { ACTIVE_SESSION_ID = localStorage.getItem('wda_session_id') || ''; } catch (err) { ACTIVE_SESSION_ID = ''; }
  window.__activeSessionId = () => ACTIVE_SESSION_ID;
  // 岗位身份只保存员工 id，不把岗位说明或权限策略放进浏览器存储。
  // state 回来后还会再次校验它是否仍是后端真实员工，未知 id 会被清掉。
  window.__employeeMeta = (() => {
    try {
      const id = String(localStorage.getItem('wda_employee_id') || '').trim();
      return id ? { employee_id: id } : {};
    } catch (err) {
      console.warn('读取岗位身份失败：', err);
      return {};
    }
  })();
  let PANEL = '';        // 当前打开的面板
  let wasBusy = false;
  let controlTimer = null;

  /* -------------------------------------------------------------- 连接 */
  function connect() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.onmessage = ev => {
      let m; try { m = JSON.parse(ev.data); } catch { return; }
      if (m.type === 'welcome') { addSys(m.hint); return; }
      if (m.type === 'operation') { addOperation(m); return; }
      // 进度事件：推理中的一条条碎片，**不能走下面的 clearPending** ——
      // 它们不是「回复」，清了就把正在显示的思考过程擦掉了。
      if (m.type === 'progress') { onProgress(m); return; }
      if (m.type !== 'ack') clearPending();
      // 排队中的下一条：只在**最终回复**时接上。
      // ack 只是"收到、处理中"的回执 —— 那时第一条还没做完，
      // 提前发出去会让两条挤在一起（而且白白多烧一次调用）。
      if (m.type !== 'ack') flushQueue();
      // >> ack 不再插一条消息 <<
      // 原来这里无条件 add()，于是「处理中 / 收到，正在处理文件…」会
      // **永久留在对话流里**（用户原话：「我不想看到这个东西，以后不要出现」）。
      // 它本来只是「告诉用户还活着」的一闪，
      // 已经有「正在思考…」那个浮动指示器在承担这件事了 ——
      // 同一个意思表达两遍，其中一遍还不消失。
      // 所以 ack 现在只喂给 pending 指示器，不进消息流。
      if (m.type === 'ack') {
        const t = m.text || '';
        setPendingNote(t.replace(/^收到[，,]?\s*/, '').replace(/[…\.]$/, ''));
        return;
      }
      const cls = m.type === 'error' ? 'err' : 'bot';
      const who = m.type === 'error' ? '错误' : '助手';
      add(m.text || '', cls, who, m.files, m.meta, m.ts);
      refresh();
    };
    ws.onclose = () => {
      alive = false; clearPending();
      // 连不上要说一声。原来只有 onclose 静默重连，
      // 用户看到的就是「点了没反应」—— 连是不是连上了都看不出来。
      showConnHint(retry === 0 ? '正在连接后端…' : '连接断开，正在重试…');
      setTimeout(connect, Math.min(1000 * Math.pow(1.6, retry++), 8000));
    };
    ws.onerror = () => {
      // onerror 之后一定跟onclose，这里只记状态，不重复提示
      showConnHint('连不上后端（控制台服务可能没起来）', true);
    };
    ws.onopen = () => {
      clearConnHint();
      alive = true; retry = 0; refresh();
    };
  }

  /* 后端连不上时的横幅。
     **必须有** —— 静默失败会让人以为是界面坏了，其实是没连上。 */
  let _connEl = null;
  let _connTimer = null;
  function showConnHint(text, isErr) {
    if (!_connEl) {
      _connEl = el('div', 'conn-hint');
      _connEl.id = 'conn-hint';
      document.body.appendChild(_connEl);
    }
    // >> 浏览器的原始报错不许直接显示给用户 <<
    // 「读不到设置: Failed to fetch」是开发语言。用户需要知道的是
    // 「出了什么事、要不要我做什么」—— 这里统一翻译。
    _connEl.textContent = String(text || '')
      .replace(/Failed to fetch/gi, '网络没通')
      .replace(/读不到设置[：:].*/, '设置没同步，先用默认值');
    _connEl.classList.toggle('bad', !!isErr);
    _connEl.style.display = 'flex';
    // 连接类提示会自己好；不自动消失就会一直赖在角落
    if (_connTimer) clearTimeout(_connTimer);
    _connTimer = setTimeout(clearConnHint, 6000);
  }
  function clearConnHint() {
    if (_connTimer) { clearTimeout(_connTimer); _connTimer = null; }
    if (_connEl) { _connEl.style.display = 'none'; _connEl.textContent = ''; }
  }

  /* -------------------------------------------------------------- 渲染 */

  /* RENDER-CORE-START
     下面这段被 脚本/渲染测试.js 从本文件里原样抽出来做单元测试。
     改这里之后跑一次：
         node 脚本/渲染测试.js
     保证「对齐块识别」在各种真实输出上都不出错。 */

  const esc = s => String(s).replace(/[&<>"']/g, c =>
    ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c]));

  /* ---------------------------------------------------------- 请求助手
     >> 这两个函数是从缺陷里长出来的 <<
     建档流程（首次引导）调了 `post('/api/onboarding/start')`，
     而**全前端没有任何地方定义过 post** —— 用户第一次打开产品，
     点「开始建档」立刻看到「没能开始建档：post is not defined」。
     这条路径从上线到现在没被人点通过，因为自检从不点建档卡片。

     现在补上，并且**失败要抛**（调用方各自有 catch 和文案），
     不返回 null —— 返回 null 会让调用方走进「假成功」分支。 */
  async function post(url, body) {
    const r = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    let data = {};
    try {
      data = await r.json();
    } catch (e) {
      console.warn('POST 响应不是 JSON：', e);
    }
    if (!r.ok && data && data.detail) {
      throw new Error(data.detail);
    }
    return data;
  }

  async function get(url) {
    const r = await fetch(url);
    let data = {};
    try {
      data = await r.json();
    } catch (e) {
      console.warn('GET 响应不是 JSON：', e);
    }
    if (!r.ok && data && data.detail) {
      throw new Error(data.detail);
    }
    return data;
  }

  /* 上下文窗口 / 输出上限的 token 数 -> 短标签。
     两处要用（模型弹层、更多设置页），写在顶层免得各写一份写歪 ——
     1000 和 1000000 都存在，用 Math.round(v/1000) 会把 1M 显示成「1000K」。 */
  const fmtCtx = v => (v >= 1000000 ? (v / 1000000) + 'M'
    : (v >= 1000 ? Math.round(v / 1000) + 'K' : String(v)));

  /* 对齐块识别
     ------------------------------------------------------------------
     Agent 的表格/清单是按显示宽度补空格对齐的，比例字体会让它散架，
     必须整块切到等宽字体渲染。但哪几行属于同一块，得判准。

     判据用两级信号（踩过的坑：早期版本用「行首 + 行内必须有空格」的
     锚定正则，结果「新建 DOCX 文档 (2).docx」这种**文件名里自带空格**
     的行匹配失败，整张表被切成一堆碎片）：

       强信号  行首有 2 个以上空格 —— 沿用 markdown 缩进代码块的约定，
                或者本身就是表格分隔线
       弱信号  行内出现连续 2 个以上空格（列间距）
                单独一行不算，连续两行以上才认，避免正文里偶然的
                双空格把整段变成等宽
  */
  const hasIndent = ln => /^\s{2,}\S/.test(ln);
  const isRule    = ln => /^\s*-{3,}(\s+-{3,})+/.test(ln);
  const hasGap    = ln => /\S\s{2,}\S/.test(ln);

  function markAligned(lines) {
    const flag = lines.map((ln, i) =>
      !lines._drop?.[i] && (lines._force?.[i] || hasIndent(ln) || isRule(ln)));

    let i = 0;
    while (i < lines.length) {
      if (flag[i] || lines._drop?.[i] || !hasGap(lines[i])) { i++; continue; }
      let j = i;
      while (j < lines.length && hasGap(lines[j]) && lines[j].trim() !== '') { flag[j] = true; j++; }
      if (j - i < 2) for (let k = i; k < j; k++) flag[k] = false;
      i = j > i ? j : i + 1;
    }
    return flag;
  }

  // 行内 markdown。只作用于正文，不能碰等宽块的内容，
  // 否则表格里的 `*` 或 `#` 会被当成语法吃掉。
  const inlineMd = t => t
    .replace(/^#{1,3}\s+(.+)$/gm, '<h3>$1</h3>')
    .replace(/`([^`\n]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');

  function renderMarkdown(raw) {
    let lines = esc(raw).split('\n');

    // --- 先处理 ``` 围栏：围栏之间的行强制等宽，围栏标记本身丢掉
    const force = new Array(lines.length).fill(false);
    const drop  = new Array(lines.length).fill(false);
    let inFence = false;
    lines.forEach((ln, i) => {
      if (/^\s*```/.test(ln)) { drop[i] = true; inFence = !inFence; return; }
      if (inFence) force[i] = true;
    });
    lines._force = force;
    lines._drop = drop;

    const flag = markAligned(lines);
    const parts = [];   // 已经final的 HTML 片段
    let prose = [];     // 正在累积的正文
    let mono = [];      // 正在累积的等宽块

    const flushProse = () => {
      if (!prose.length) return;
      const seg = prose.join('\n');
      prose = [];
      // 段落切分只在这里做 —— 绝不能对整体 html 做 split，
      // 否则会把 <pre> 内部的空行也切开，等宽块被劈成两半。
      for (const chunk of seg.split(/\n{2,}/)) {
        const t = chunk.trim();
        if (t) parts.push('<p>' + inlineMd(t).replace(/\n/g, '<br>') + '</p>');
      }
    };
    const flushMono = () => {
      if (!mono.length) return;
      parts.push('<pre>' + mono.join('\n').replace(/\s+$/, '') + '</pre>');
      mono = [];
    };

    let k = 0;
    while (k < lines.length) {
      if (drop[k]) { k++; continue; }

      if (flag[k]) {
        flushProse();
        // 吞掉块内部的空行：表格中间的留白不该把一块切成两块
        while (k < lines.length &&
               (drop[k] || flag[k] ||
                (lines[k].trim() === '' && (flag[k + 1] || drop[k + 1])))) {
          if (!drop[k]) mono.push(lines[k]);
          k++;
        }
        flushMono();
        continue;
      }

      prose.push(lines[k]);
      k++;
    }
    flushProse();
    flushMono();

    return parts.join('\n');
  }

  /** 把逐条留档的进度事件归并成「一次动作一行」。
   *
   *  后端 `_progress_sink` 是**按事件逐条**留档的，所以一次工具调用
   *  会占两条：tool_start（开始）和 tool_end（结果）。
   *  直接渲染就变成两行重复文字。归并后每行自带 ok/summary。
   *  纯函数、不碰 DOM —— 这样能单独测。
   */
  function mergeSteps(steps) {
