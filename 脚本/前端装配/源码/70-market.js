/* ==========================================================================
   70-market.js — 技能市场/找技能
   取自原 app.js 第 1928-2344 行（连续区间，顺序未改）
 ========================================================================== */
  function renderMarketView() {
    const host = $('v-market');
    const sk = ST.skills || {};
    const installed = sk.items || [];
    const q = (window.__mkQ2 || '').trim();
    const src = window.__skSrc || 'github';
    const cat = window.__mkCat2 || 'installed';

    // 分类（这是「左栏」该干的事：筛选，不是塞功能入口）
    const cats = [
      ['installed', '已安装', installed.length],
      ['builtin', '内置', installed.filter(s => s.builtin).length],
      ['external', '外部', installed.filter(s => !s.builtin).length],
    ];

    let list;
    if (cat === 'installed' || cat === 'builtin' || cat === 'external') {
      list = installed.filter(s => cat === 'installed' ? true
        : (cat === 'builtin' ? s.builtin : !s.builtin));
      if (q) {
        const lq = q.toLowerCase();
        list = list.filter(s => [s.title, s.description, s.id, ...(s.triggers || [])]
          .some(v => String(v || '').toLowerCase().includes(lq)));
      }
    } else {
      list = (window.__skData || {}).items || [];
    }

    host.innerHTML =
      '<div class="mk-hero">'
      + '<h1>' + (cat === 'search' ? '从 GitHub 找技能' : '技能市场') + '</h1>'
      + '<p>' + (cat === 'search'
        ? '直接搜 GitHub / Gitee 上别人写好的技能。搜到就装，不用先知道仓库地址。'
        : '这里是你装过的技能。装了哪些、能干什么、说哪句话能触发，都写清楚了。') + '</p>'
      + '</div>'
      + '<div class="mk-source">'
      + '<div class="mk-source-row">'
      + `<input id="mk-src-in" placeholder="GitHub 地址 / zip 直链 / 本机目录" value="${esc(window.__mkSrcVal || '')}">`
      + '<button class="btn s" id="mk-src-go">预览审计</button>'
      + '</div>'
      + '<div class="mk-source-hint">支持 github.com/owner/repo/tree/main/skills/xxx、.zip / .tar.gz 直链，或本机目录。'
      + '装之前先审计，有硬拦项直接拒绝。</div>'
      + '<div id="mk-audit"></div>'
      + '</div>'
      + '<div class="mk-body">'
      + '<div class="mk-filters"><div class="mk-fl">分类</div>'
      + '<button class="mk-fitem' + (cat === 'search' ? ' on' : '') + '" data-c="search">'
      + `${ICO.search}<span>搜索 GitHub</span></button>`
      + cats.map(([k, l, n]) =>
        `<button class="mk-fitem${cat === k ? ' on' : ''}" data-c="${k}">`
        + `${ICO.skill}<span>${l}</span><span class="n">${n}</span></button>`).join('')
      + '</div>'
      + '<div class="mk-main">'
      + '<div class="mk-bar2">'
      + `<span class="t">${cat === 'search' ? '搜索结果' : l0(cat)}</span>`
      + `<span class="n" style="font-size:12px;color:var(--ink-3)">${list.length} 项</span>`
      + '<span class="sp">'
      + '<div class="mk-src-toggle">'
      + `<button data-s="github" class="${src === 'github' ? 'on' : ''}">GitHub</button>`
      + `<button data-s="gitee" class="${src === 'gitee' ? 'on' : ''}">Gitee</button>`
      + '</div>'
      + '<button class="btn s" id="mk-go">搜「' + esc(q || 'excel') + '」</button>'
      + '</span></div>'
      + '<div id="mk-list"></div>'
      + '</div></div>';

    function l0(k) {
      return { installed: '已安装', builtin: '内置技能', external: '外部技能' }[k] || '技能';
    }

    // 左栏筛选
    host.querySelectorAll('.mk-fitem').forEach(b => {
      b.onclick = () => {
        window.__mkCat2 = b.dataset.c;
        if (b.dataset.c === 'search') { switchView('market'); doSearchIn(q || window.__skQ || ''); }
        else { window.__mkCat2 = b.dataset.c; renderMarketView(); }
      };
    });
    // 来源切换
    host.querySelectorAll('.mk-src-toggle button').forEach(b => {
      b.onclick = () => {
        window.__skSrc = b.dataset.s;
        if (cat === 'search') doSearchIn(q);
        else renderMarketView();
      };
    });
    $('mk-go').onclick = () => doSearchIn($('tb-q') ? $('tb-q').value : q);

    // 从链接安装：预览 → 审计结果 →（选子目录）→ 确认安装
    const srcIn = $('mk-src-in');
    if (srcIn) {
      srcIn.oninput = () => { window.__mkSrcVal = srcIn.value; };
      srcIn.onkeydown = (e) => { if (e.key === 'Enter') mkPreviewSource(); };
    }
    const srcGo = $('mk-src-go');
    if (srcGo) srcGo.onclick = () => mkPreviewSource();
    mkRenderAudit();

    const listBox = $('mk-list');
    if (!list.length) {
      listBox.innerHTML = '<div class="mk-empty">'
        + (cat === 'search' ? '上面输个词，或点左侧「搜索 GitHub」。'
          : '这里还是空的。左侧点「搜索 GitHub」去找。') + '</div>';
      return;
    }
    const grid = el('div', cat === 'search' ? 'sk-wall' : 'mk-grid');
    for (const it of list) {
      grid.appendChild(cat === 'search' ? remoteCard(it) : localCard(it));
    }
    listBox.appendChild(grid);
  }

  /* 搜索结果里点「安装」：把地址填进来源框，走同一条审计路。
     不再直接发聊天命令 —— 那条路要先回一段文字再让用户说「确认执行」，
     在商城界面里看起来像「点了没反应」。 */
  function mkUseRemote(url) {
    window.__mkSrcVal = String(url || '');
    if (currentView() !== 'market') switchView('market');
    const input = $('mk-src-in');
    if (input) {
      input.value = window.__mkSrcVal;
      mkPreviewSource();
      const box = $('mk-audit');
      if (box && box.scrollIntoView) box.scrollIntoView({ block: 'nearest' });
      return;
    }
    // 旧视图没有来源框：切到市场视图再试一次。
    window.__mkCat2 = 'search';
    renderMarketView();
    const again = $('mk-src-in');
    if (again) {
      again.value = window.__mkSrcVal;
      mkPreviewSource();
    }
  }

  /* 从任意来源安装：GitHub 仓库 / 子目录 / 压缩包直链 / 本机目录。
     两步式（预览 → 确认），因为代码技能和 Agent 同进程、权限一样，
     「点一下直接装」不该存在。 */
  async function mkPreviewSource() {
    const input = $('mk-src-in');
    const src = String((input && input.value) || window.__mkSrcVal || '').trim();
    if (!src) { if (input) input.focus(); return; }
    window.__mkSrcVal = src;
    if (input) input.value = src;
    window.__mkAudit = { source: src, subdir: '', data: null, loading: true };
    const box = $('mk-audit');
    if (box) box.innerHTML = '<div class="mk-audit"><div class="mk-audit-desc">正在拉取来源并审计…（克隆仓库可能要十几秒）</div></div>';
    const go = $('mk-src-go');
    if (go) { go.disabled = true; go.textContent = '审计中…'; }
    let data;
    try {
      const r = await fetch('/api/skills/preview', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source: src, uid: UID }),
      });
      data = await r.json();
    } catch {
      data = { ok: false, message: '预览请求没发出去，检查网络。' };
    }
    if (go) { go.disabled = false; go.textContent = '预览审计'; }
    const cands = ((data.audit || {}).candidates || []);
    // 只有一个候选时直接选它，省一步点击；多个必须让用户挑。
    window.__mkAudit = {
      source: src, subdir: cands.length === 1 ? String(cands[0].subdir || '') : '', data,
    };
    mkRenderAudit();
  }

  function mkRenderAudit() {
    const box = $('mk-audit');
    if (!box) return;
    const st = window.__mkAudit;
    if (!st) { box.innerHTML = ''; return; }
    if (st.loading) return;
    const d = st.data || {};
    const a = d.audit || {};
    const hard = a.hard || [];
    const warn = a.warn || [];
    const cands = a.candidates || [];
    const ok = d.ok === true;
    let h = '<div class="mk-audit' + (ok ? '' : ' bad') + '">';
    h += '<div class="mk-audit-title">' + (ok ? '审计通过' : '不能直接安装') + '</div>';
    h += '<div class="mk-audit-desc">' + esc(a.desc || d.message || '') + '</div>';
    if (hard.length) {
      h += '<div class="mk-audit-h">硬拦项（代码技能与 Agent 同权限，直接拒绝）</div><ul>'
        + hard.slice(0, 8).map(x => '<li>' + esc(x) + '</li>').join('') + '</ul>';
    }
    if (warn.length) {
      h += '<div class="mk-audit-h">提醒（不阻止安装，但你该知道）</div><ul>'
        + warn.slice(0, 8).map(x => '<li>' + esc(x) + '</li>').join('') + '</ul>';
    }
    if (cands.length > 1) {
      h += '<div class="mk-audit-h">这个来源里有 ' + cands.length + ' 个技能，选一个装</div><div class="mk-cands">';
      h += cands.map(c => {
        const sub = String(c.subdir || '');
        return '<button class="mk-cand' + (String(st.subdir || '') === sub ? ' on' : '')
          + '" data-sub="' + esc(sub) + '">' + esc(c.title || sub || '根目录') + '</button>';
      }).join('');
      h += '</div>';
    }
    if (ok) {
      h += '<div class="mk-audit-actions"><button class="btn s" id="mk-do-install">确认安装'
        + (st.subdir ? ' · ' + esc(st.subdir) : '') + '</button></div>';
    }
    h += '</div>';
    box.innerHTML = h;

    box.querySelectorAll('.mk-cand').forEach(b => {
      b.onclick = () => {
        if (!window.__mkAudit) return;
        window.__mkAudit.subdir = b.dataset.sub || '';
        mkRenderAudit();
      };
    });
    const go = $('mk-do-install');
    if (go) go.onclick = mkInstallNow;
  }

  async function mkInstallNow() {
    const st = window.__mkAudit;
    if (!st || !st.data || st.data.ok !== true) return;
    const btn = $('mk-do-install');
    if (btn) { btn.disabled = true; btn.textContent = '安装中…'; }
    let d;
    try {
      const r = await fetch('/api/skills/install', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          source: st.source, subdir: st.subdir || '', confirm: true, uid: UID,
        }),
      });
      d = await r.json();
    } catch {
      d = { ok: false, message: '安装请求没发出去，检查网络。' };
    }
    window.__mkAudit = Object.assign({}, st, { data: d });
    mkRenderAudit();
    if (d.ok) {
      window.__mkSrcVal = '';
      await refresh();
    }
  }

  function localCard(s) {
    const ch = (s.title || s.id || '?').trim()[0] || '?';
    const prov = ((ST.skills || {}).provenance || {})[s.id];
    const c = el('div', 'mk-card');
    c.innerHTML =
      '<div class="mk-card-h">'
      + mkIcon(s)
      + `<div><b>${esc(s.title)}</b><div class="mk-sub">${esc(s.kind)} · v${esc(s.version)}</div></div>`
      + `<span class="mk-badge${s.builtin ? ' on' : ''}">${s.builtin ? '内置' : '已装'}</span>`
      + '</div>'
      + (s.description ? `<div class="mk-desc">${esc(s.description)}</div>` : '')
      + (prov ? `<div class="mk-prov">来源 ${esc(prov.source || '')}</div>` : '')
      + ((s.triggers || []).length ? '<div class="mk-tags">'
          + s.triggers.slice(0, 3).map(t => `<span class="mk-tag">${esc(t)}</span>`).join('')
          + '</div>' : '');
    c.onclick = () => openPanel('skills');
    return c;
  }

  function remoteCard(it) {
    const ch = (it.name || '?').split('/')[0].trim()[0] || '?';
    const c = el('div', 'sk-rcard');
    c.innerHTML =
      '<div class="sk-rhead">'
      + `<div class="sk-rico" style="background:${skColorOf(it)}">${esc(ch)}</div>`
      + `<div><b>${esc(it.name)}</b>`
      + `<div class="sk-rnote">${esc(it.lang || '')}`
      + `${it.updated ? ' · 更新 ' + esc(it.updated) : ''}</div></div>`
      + '</div>'
      + (it.desc ? `<div class="sk-rdesc">${esc(it.desc)}</div>` : '')
      + '<div class="sk-rfoot">'
      + `<span class="sk-stars">${ICO.star}${(it.stars || 0).toLocaleString()} 收藏</span>`
      + '<button class="sk-install">安装</button></div>';
    const btn = c.querySelector('.sk-install');
    btn.onclick = () => {
      btn.disabled = true;
      btn.textContent = '装入中…';
      mkUseRemote(it.url);
    };
    return c;
  }

  async function doSearchIn(q) {
    window.__mkCat2 = 'search';
    window.__skQ = q || '';
    window.__view = 'market';
    window.__skData = { items: [] };
    renderMarketView();
    try {
      const src = window.__skSrc || 'github';
      const r = await fetch('/api/skills/search?q=' + encodeURIComponent(q || '')
        + '&source=' + src + '&limit=30');
      window.__skData = await r.json();
    } catch {
      window.__skData = { error: '搜索请求没发出去，检查网络。' };
    }
    if (currentView() === 'market') renderMarketView();
  }

  /* ═══════════════════════ 技能搜索（GitHub / Gitee）═══════════════════════
   用户原话：「无法从 github 上拉技能和插件」—— 问题不是不能装，
   是**只能知道地址才能装**，把最难的一步（找）推给了用户。
   这里做：搜 → 看卡片（收藏量、简介、语言）→ 一键装 → 审计 → 确认。 */
  const SK_COLORS = ['#4f7cff', '#22b07d', '#f2a437', '#9a67ea', '#e5484d', '#12a5b0',
                     '#e0559b', '#3f8f4a', '#5c6bc0'];

  function skColorOf(s) {
    let h = 0;
    for (const c of String(s.name || '')) h = (h * 31 + c.charCodeAt(0)) & 0xffff;
    return SK_COLORS[h % SK_COLORS.length];
  }

  function renderFinder() {
    const host = $('sk-finder');
    if (window.__skFinder !== true) {
      if (host.childElementCount) host.innerHTML = '';
      return;
    }
    const lg = $('log');
    if (lg) lg.style.display = 'none';

    const q = window.__skQ || '';
    const src = window.__skSrc || 'github';
    const loading = window.__skLoading === true;
    const data = window.__skData || {};

    host.innerHTML =
      '<div class="sk-fbar">'
      + `<div class="mk-search-wrap" style="margin-left:0;flex:1;max-width:420px">`
      + `${ICO.search}<input class="mk-search" id="sk-q" style="width:100%;max-width:none" `
      + `placeholder="搜 GitHub 上的技能，比如 excel、文档写作、翻译…" value="${esc(q)}"></div>`
      + '<div class="sk-src">'
      + `<button data-src="github" class="${src === 'github' ? 'on' : ''}">GitHub</button>`
      + `<button data-src="gitee" class="${src === 'gitee' ? 'on' : ''}">Gitee</button>`
      + '</div>'
      + '<button class="btn s" id="sk-back">回到已安装</button>'
      + '</div>'
      + '<div class="sk-fchips" id="sk-chips"></div>'
      + '<div id="sk-wall"></div>';

    // 搜索框
    const qi = $('sk-q');
    qi.oninput = () => { window.__skQ = qi.value; };
    qi.onkeydown = (e) => {
      if (e.key === 'Enter') doSkillSearch(qi.value);
    };

    // 来源切换
    host.querySelectorAll('.sk-src button').forEach(b => {
      b.onclick = () => {
        window.__skSrc = b.dataset.src;
        if (window.__skQ) doSkillSearch(window.__skQ);
        else renderFinder();
      };
    });

    // 回已安装
    $('sk-back').onclick = () => {
      window.__skFinder = false;
      window.__skMarket = true;
      renderFinder();
      renderMarket();
    };

    // 快捷标签
    const chips = $('sk-chips');
    const presets = data.presets || [];
    const allChip = document.createElement('button');
    allChip.className = 'sk-fchip' + (q ? '' : ' on');
    allChip.textContent = '全部';
    allChip.onclick = () => { window.__skQ = ''; window.__skData = {}; renderFinder(); };
    chips.appendChild(allChip);
    for (const p of presets) {
      const b = document.createElement('button');
      b.className = 'sk-fchip' + (q === p.q ? ' on' : '');
      b.textContent = p.label;
      b.onclick = () => doSkillSearch(p.q);
      chips.appendChild(b);
    }
    if (q) {
      const go = document.createElement('button');
      go.className = 'sk-fchip on';
      go.textContent = '搜索「' + q + '」';
      go.onclick = () => doSkillSearch(q);
      chips.appendChild(go);
    }

    const wall = $('sk-wall');
    if (loading) {
      wall.innerHTML = '<div class="mk-empty">正在搜 ' + esc(src) + '…</div>';
      return;
    }
    if (data.error) {
      wall.innerHTML = '<div class="mk-empty">' + esc(data.error) + '</div>';
      return;
    }
    const items = data.items || [];
    if (!items.length) {
      wall.innerHTML = '<div class="mk-empty">'
        + (q ? '换个词试试 —— 搜技能的<b>用途</b>比搜技术名准，比如「做表格」而不是「excel」'
             : '上面点个标签，或者自己搜一个关键词。') + '</div>';
      return;
    }

    wall.innerHTML = '<div class="sk-wall"></div>';
    const grid = wall.firstChild;
    for (const it of items) {
      const ch = (it.name || '?').split('/')[0].trim()[0] || '?';
      const card = document.createElement('div');
      card.className = 'sk-rcard';
      card.innerHTML =
        '<div class="sk-rhead">'
        + `<div class="sk-rico" style="background:${skColorOf(it)}">${esc(ch)}</div>`
        + `<div><b>${esc(it.name)}</b>`
        + `<div class="sk-rnote">${esc(it.lang || '')}${it.updated ? ' · 更新 ' + esc(it.updated) : ''}</div></div>`
        + '</div>'
        + (it.desc ? `<div class="sk-rdesc">${esc(it.desc)}</div>` : '')
        + '<div class="sk-rfoot">'
        + `<span class="sk-stars">${ICO.star}${(it.stars || 0).toLocaleString()} 收藏</span>`
        + `<button class="sk-install">安装</button>`
        + '</div>';
      const btn = card.querySelector('.sk-install');
      btn.onclick = () => {
        btn.disabled = true;
        btn.textContent = '装入中…';
        mkUseRemote(it.url);
      };
      grid.appendChild(card);
    }
  }

  // 旧入口保留转发（旧的聊天内搜索 UI 已并入市场视图）
  async function doSkillSearch(q) { await doSearchIn(q); return; }
  async function _old_doSkillSearch(q) {
    window.__skFinder = true;
    window.__skMarket = false;
    window.__skQ = q || '';
    window.__skLoading = true;
    window.__skData = { presets: (window.__skData || {}).presets || [] };
    renderFinder();
    try {
      const src = window.__skSrc || 'github';
      const r = await fetch('/api/skills/search?q=' + encodeURIComponent(q || '')
        + '&source=' + src + '&limit=30');
      const d = await r.json();
      window.__skData = d;
    } catch {
      window.__skData = { error: '搜索请求没发出去，检查网络。', presets: [] };
    }
    window.__skLoading = false;
    renderFinder();
  }

  /* ═══════════════════════ 技能市场 ═══════════════════════ */
  /* 用户原话：「插件市场为什么要做成侧边栏？它应该有自己的图形按钮」。
     所以这里做主内容区的图形化入口：顶部 tab + 分类 + 搜索 + 卡片墙。
     侧栏那个入口保留（当快捷方式），但不再��唯一去处。 */
  const MK_ICON_COLORS = ['#4f7cff', '#22b07d', '#f2a437', '#9a67ea', '#e5484d', '#12a5b0'];

  function mkIcon(s) {
    // 用 id 首字母 + 颜色轮换，稳定且一眼能区分
    const ch = (s.title || s.id || '?').trim()[0] || '?';
    let h = 0;
    for (const c of String(s.id || s.title || '')) h = (h * 31 + c.charCodeAt(0)) & 0xffff;
    const color = MK_ICON_COLORS[h % MK_ICON_COLORS.length];
    return `<div class="mk-ico" style="background:${color}">${esc(ch)}</div>`;
  }

  function renderMarket() {
    const host = $('market-top');
    const items = (ST.skills || {}).items || [];
    const openMarket = window.__skMarket === true;

    // 三个视图互斥：市场 / 找技能 / 纯聊天
    if (openMarket) {
      window.__skFinder = false;
      if (host.childElementCount) host.innerHTML = '';
    }
    if (!openMarket) {
      if (host.childElementCount) host.innerHTML = '';
      const lg = $('log');
      if (lg && lg.style.display === 'none' && window.__skFinder !== true) {
        lg.style.display = '';
      }
      return;
    }

    const q = (window.__mkQ || '').trim();
    const cat = window.__mkCat || 'all';

    host.innerHTML =
      '<div class="mk-bar">'
      + '<div class="mk-tabs">'
      +   `<button class="mk-tab on" data-tab="skills">${ICO.skill}技能市场</button>`
      +   `<button class="mk-tab" data-tab="installed">${ICO.check}已安装</button>`
      + '</div>'
      + '<div class="mk-search-wrap">'
      +   `${ICO.search}<input class="mk-search" id="mk-q" placeholder="搜索技能、触发词…" value="${esc(q)}">`
      + '</div>'
      + '</div>'
      + '<div class="mk-cats" id="mk-cats"></div>'
      + '<div class="mk-grid" id="mk-grid"></div>';

    const grid = $('mk-grid');
    const cats = $('mk-cats');

    // 分类：内置 / 外部（先按这个分，够用且好懂）
    const defs = [['all', '全部'], ['builtin', '内置'], ['external', '已装外部']];
    for (const [key, label] of defs) {
      const b = el('button', 'mk-cat' + (cat === key ? ' on' : ''), label);
      b.onclick = () => { window.__mkCat = key; renderMarket(); };
      cats.appendChild(b);
    }

    // 过滤
    let hit = items.filter(k => {
      if (cat === 'builtin' && !k.builtin) return false;
      if (cat === 'external' && k.builtin) return false;
      if (!q) return true;
      return [k.title, k.description, k.id, ...(k.triggers || [])]
        .some(v => String(v || '').toLowerCase().includes(q.toLowerCase()));
    });

    if (!hit.length) {
      grid.innerHTML = `<div class="mk-empty">${items.length
        ? '没有匹配的技能。换个词试试。'
        : '还没有技能。下面点「安装技能」装第一个。'}</div>`;
    }

    for (const k of hit) {
      const c = el('div', 'mk-card');
      c.innerHTML =
        '<div class="mk-card-h">'
        + mkIcon(k)
        + `<div><b>${esc(k.title)}</b>`
        + `<div class="mk-sub">${esc(k.kind)} · v${esc(k.version)}</div></div>`
        + `<span class="mk-badge${k.builtin ? ' on' : ''}">${k.builtin ? '内置' : '已装'}</span>`
        + '</div>'
        + (k.description ? `<div class="mk-desc">${esc(k.description)}</div>` : '')
        + ((k.triggers || []).length
            ? '<div class="mk-tags">' + k.triggers.slice(0, 3)
                .map(t => `<span class="mk-tag">${esc(t)}</span>`).join('') + '</div>'
            : '');
      c.onclick = () => openPanel('skills');
      grid.appendChild(c);
    }

    // 搜索：输入即筛（不重画整个页面，只重画卡片区）
    const si = $('mk-q');
    si.oninput = () => {
      window.__mkQ = si.value;
      const pos = si.selectionStart;
      renderMarket();
      const n = $('mk-q');
      if (n) { n.focus(); n.setSelectionRange(pos, pos); }
    };
  }

  function toggleMarket() {
    window.__skMarket = !(window.__skMarket === true);
    window.__skFinder = false;
    renderMarket();
    renderFinder();
  }

  /* ---------------------------------------------------- 模型选择弹层 */
