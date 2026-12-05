/* ==========================================================================
   40-sidebar.js — 左栏 + 控制指示 + 面板外框
   取自原 app.js 第 1209-1408 行（连续区间，顺序未改）
 ========================================================================== */
  function renderSide(st) {
    const sp = st.spaces || {}, tk = st.tasks || {}, sc = st.schedules || {};
    const pf = st.profile || {}, sk = st.skills || {}, cx = st.context || {};
    const wx = st.wechat || {};

    // --- 导航（照 LobeChat：顶部平铺 / 中分手风琴分组 / 弹性分隔 / 底部平铺）
    const nav = $('nav');
    nav.innerHTML = '';   // 布局交给 CSS，别在这儿手写 style

    // 顶部平铺：最常用的三个
    //
    // 这里原来还有一条「新建任务」，跟侧栏顶上那颗大按钮是**同一个动作**。
    // 重复入口不是「方便」，是让人怀疑这两个是不是不同的事 ——
    // 用户原话：「"新建"和"新建箱"是两个东西」。
    // 同一个动作只留一个入口。
    nav.appendChild(navRow('profile', '数字员工', (st.employees || {}).count || null,
      () => switchView('employees')));
    nav.appendChild(navRow('skill', '技能市场', sk.count || 0,
      () => switchView('market')));
    nav.appendChild(navRow('code', '代码 / 版本', null, () => openPanel('code')));

    // 中部手风琴分组
    const acc = (key, label, rows) => {
      const closed = (window.__accClosed || {})[key] === true;
      const box = el('div', 'acc' + (closed ? ' closed' : ''));
      const h = el('button', 'acc-h');
      h.innerHTML = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor"
        stroke-width="1.8"><path d="M4 6l4 4 4-4" stroke-linecap="round"
        stroke-linejoin="round"/></svg><span>${esc(label)}</span>`
        + (rows.some(r => r.n != null) ? `<span class="n">${rows.find(r => r.n != null).n}</span>` : '');
      h.onclick = () => {
        const nowClosed = box.classList.toggle('closed');
        window.__accClosed = window.__accClosed || {};
        window.__accClosed[key] = nowClosed;
      };
      box.appendChild(h);
      const body = el('div', 'acc-b');
      for (const r of rows) {
        if (r.sep) { body.appendChild(el('div', 'side-sec', esc(r.sep))); continue; }
        body.appendChild(navRow(r.icon, r.label, r.n, r.go, r.dot));
      }
      box.appendChild(body);
      nav.appendChild(box);
      return box;
    };

    acc('cap', '能力', [
      { icon: 'plug', label: '插件', n: (st.plugins || {}).stats
        ? ((st.plugins.stats.on || 0) + '/' + (st.plugins.stats.total || 0)) : null,
        go: () => openPanel('plugins') },
      { icon: 'tool', label: '工具清单', n: (st.catalog || {}).count ?? null,
        go: () => openPanel('catalog') },
      { icon: 'plug', label: 'MCP 接入', n: (st.mcp || {}).tool_count || null,
        go: () => switchView('mcp') },
    ]);
    acc('data', '数据', [
      { icon: 'lib', label: '资料库', n: (sp.files || []).length || null,
        go: () => openPanel('library') },
      { icon: 'clock', label: '定时任务', n: sc.count || null,
        go: () => openPanel('schedules') },
      { icon: 'profile', label: '档案', n: pf.count || null,
        go: () => openPanel('profile') },
    ]);
    acc('sys', '系统', [
      { icon: 'wechat', label: '微信接入', n: wx.connected ? 1 : 0,
        go: () => openPanel('wechat'), dot: true },
      { icon: 'shield', label: '隐私', n: null, go: () => openPanel('privacy') },
      { icon: 'cog', label: '设置', n: null, go: () => openSettingsModal() },
    ]);

    // --- 列表
    const lists = $('lists');
    lists.innerHTML = '';

    const g1 = group(lists, '任务', (tk.open || []).length, newTask, '新建一条任务');
    const opens = tk.open || [], dones = tk.done || [];
    if (!opens.length && !dones.length) {
      hint(g1, [{ a: '新建一条', go: newTask },
                { after: '，比如「周五前交周报」' }]);
    }
    for (const t of opens) g1.appendChild(row({
      box: true, text: t.title, right: '#' + t.id, title: '点一下标成完成',
      onclick: () => send('完成 ' + t.id) }));
    for (const t of dones.slice(-3)) g1.appendChild(row({
      box: true, cls: 'done', text: t.title, right: '#' + t.id, title: '点一下恢复',
      onclick: () => send('恢复任务 ' + t.id) }));

    // 「新建任务」和「新建空间」是两件事，措辞必须一眼分得开。
    // 用户原话：「"新建"和"新建箱"是两个东西」——
    // 之前两个分组头上都只挂一个「+」，tooltip 还都叫「新建」，
    // 光看图标根本分不出按下去会发生什么。
    const g2 = group(lists, '空间（换一批文件的工作目录）', sp.count || 0,
                     () => newSpace(), '新建空间：一个独立的文件目录');
    for (const s of (sp.items || [])) g2.appendChild(row({
      cls: s.active ? 'on' : '', mk: s.active ? '›' : '',
      text: s.title, right: s.files ? s.files + ' 文件' : '', title: s.slug,
      onclick: s.active ? null : () => send('切换空间 ' + s.title) }));

    // --- 用量
    const u = el('div', 'usage' + (cx.level === 'critical' ? ' crit' : cx.level === 'warn' ? ' warn' : ''));
    u.innerHTML = `<div class="bar"><div class="fill" style="width:${Math.min(100, cx.percent || 0)}%"></div></div>
      <div class="t"><span>上下文</span><span>${cx.percent || 0}% · 历史 ${cx.messages || 0} 条</span></div>`;
    u.onclick = ev => { ev.stopPropagation(); openContextPop(u); };
    u.style.cursor = 'pointer';
    lists.appendChild(u);

    // --- 底栏
    // >> 别把内部 uid 怼到用户脸上 <<
    // 原来是 `local-qq4ph5` 这种随机串 —— 用户既不认识也不需要，
    // 还让界面显得像调试工具。本机用户就显示「本机」。
    const shown = (/^local-/i.test(UID) || UID.length > 18) ? '本机' : UID;
    $('foot-name').textContent = shown;
    $('foot-ava').textContent = (shown[0] || 'M').toUpperCase();

    // --- 顶栏
    const pct = cx.percent || 0;
    const lvl = cx.level === 'critical' ? 'crit' : cx.level === 'warn' ? 'warn' : '';
    gaugeFill.style.width = Math.min(100, pct) + '%';
    gaugeTxt.textContent = pct + '%';
    gauge.className = 'gauge' + (lvl ? ' ' + lvl : '');
    // 输入栏圆环：上下文每增长一点，环就填一点（与右上角同源）
    const ringFill = $('ring-fill');
    if (ringFill) {
      const CIRC = 47.1;
      ringFill.style.strokeDashoffset = String(CIRC * (1 - Math.min(1, pct / 100)));
      ringFill.style.stroke = lvl === 'crit' ? 'var(--err)'
        : (lvl === 'warn' ? 'var(--warn)' : 'var(--ok-700)');
    }
    if (st.ai) {
      $('chip-model').textContent = st.ai.model || '未配置';
      $('chip-model').title = st.ai.provider + ' · ' + (st.ai.model || '未配置')
        + '　点开设置换模型';
    }
  }

  /* -------------------------------------------------------------- 操控指示器 */
  function renderControl(c) {
    const on = !!(c && c.active);
    if (on) {
      if (!wasBusy) {
        wasBusy = true;
        controlEl.className = 'on';
        controlEl.innerHTML = `<span class="dot"></span><span class="what"></span><span class="stop">点击打断</span>`;
        controlEl.onclick = abortNow;
      }
      const what = controlEl.querySelector('.what');
      if (what) what.textContent = '正在操控你的电脑　' + (c.label || '').slice(0, 40);
      if (!controlTimer) controlTimer = setInterval(refresh, 1000);
    } else {
      if (wasBusy) { wasBusy = false; controlEl.className = ''; controlEl.innerHTML = ''; }
      if (controlTimer) { clearInterval(controlTimer); controlTimer = null; }
    }
  }
  async function abortNow() {
    try {
      const r = await (await fetch('/api/abort', { method: 'POST' })).json();
      addSys(r.note || (r.ok ? '已打断。' : '现在没有正在执行的任务。'));
      refresh();
    } catch { addSys('打断请求没发出去。'); }
  }

  /* -------------------------------------------------------------- 右侧面板 */
  const PANEL_TITLE = {
    settings: '设置', code: '代码 / 版本记录', wechat: '微信接入', skills: '技能', schedules: '定时任务',
    mcp: 'MCP 接入',
    library: '资料库', profile: '档案', usage: '用量', catalog: '能做什么',
  };
  async function openPanel(kind) {
    PANEL = kind;
    dTitle.textContent = PANEL_TITLE[kind] || '详情';
    detail.classList.add('open');
    if (kind === 'settings') await loadSettings();   // 每次打开都取最新的
    renderPanel();
  }
  function closePanel() { PANEL = ''; detail.classList.remove('open'); }

  function renderPanel() {
    if (!PANEL) return;
    DB.innerHTML = '';
    ({ settings: panelSettings, wechat: panelWechat, skills: panelSkills,
       schedules: panelSchedules, library: panelLibrary, code: panelCode,
      mcp: panelMcp, plugins: panelPlugins, privacy: panelPrivacy,
       profile: panelProfile, usage: panelUsage, catalog: panelCatalog
     }[PANEL] || (() => {}))();
  }

  function field(label, tip) {
    const f = el('div', 'field');
    f.appendChild(el('label', null, esc(label)));
    if (tip) { const t = el('div', 'tip', esc(tip)); f._tip = t; }
    DB.appendChild(f);
    return f;
  }
  function note(cls, text) {
    /* >> 两种调用方式都接 <<
       历史上有 10 处写成 note('读不到…') —— 消息被当成 CSS 类名，
       于是用户看到一个**空盒子**，class 里却塞着一整句错误提示
      （2026-10-21 冒烟抓出来的：`<div class="note 读不到工具清单：…">undefined`）。
       与其改 10 个调用点（还可能漏），不如让函数自己认：
       第二参缺省时，第一参就是消息。 */
    if (text === undefined) { text = cls; cls = 'warn'; }
    const n = el('div', 'note ' + cls, esc(text));
    n.style.whiteSpace = 'pre-wrap';
    DB.appendChild(n);
    return n;
  }

  /* ------------------------------------------------------------ 插件 */

  /* 一个列表，三种来源（内置能力 / 技能 / MCP）。
     >> 硬拦和提醒必须分开显示<<
     混在一起的后果是「19 个技能里 18 个标红」——
     一个永远亮着的警示等于没有警示，用户就不看了。 */
